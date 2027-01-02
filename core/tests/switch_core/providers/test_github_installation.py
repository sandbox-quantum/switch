import json
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from switch_core.providers.github import GitHubError, GitHubUnavailableError
from switch_core.providers.github_installation import GitHubInstallationCredentials


@pytest.fixture
def signing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        httpx.AsyncClient, "delete", AsyncMock(return_value=httpx.Response(204))
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "app.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    return GitHubInstallationCredentials.from_file("example-client", str(path)), key


def response_body():
    return {
        "token": "SYNTHETIC-INSTALLATION-TOKEN",
        "expires_at": datetime.fromtimestamp(time.time() + 3600, UTC).isoformat(),
        "permissions": {
            "contents": "write",
            "pull_requests": "write",
            "metadata": "read",
        },
        "repositories": [{"id": 789}],
    }


def user_access(permissions: object = None):
    """The person's GitHub, reaching repository 789 through installation 456."""
    repository = {
        "id": 789,
        "name": "example/project",
        "permissions": {"push": True} if permissions is None else permissions,
    }

    async def reach(token, installation_id, wanted):
        if installation_id != 456:
            return None
        return [repository] if repository["id"] in wanted else []

    return AsyncMock(installation_repositories=AsyncMock(side_effect=reach))


async def test_signs_request_and_limits_worker_to_users_selected_repository(
    signing, monkeypatch
):
    issuer, key = signing

    async def post(_client, url, **kwargs):
        assert url == "https://api.github.com/app/installations/456/access_tokens"
        assertion = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(
            assertion, key.public_key(), algorithms=["RS256"], issuer="example-client"
        )
        assert claims["exp"] - claims["iat"] == 600
        assert kwargs["json"] == {
            "repository_ids": [789],
            "permissions": {"contents": "write", "pull_requests": "write"},
        }
        return httpx.Response(201, json=response_body())

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    github = user_access()
    credential = await issuer.issue(github, "SYNTHETIC-USER-TOKEN", 456, 789)
    github.installation_repositories.assert_awaited_once_with(
        "SYNTHETIC-USER-TOKEN", 456, {789}
    )
    assert credential.repository_name == "example/project"
    assert credential.token not in repr(credential)


@pytest.mark.parametrize(
    "installation,repository", [(456, 999), (999, 789), (0, 789), (True, 789)]
)
async def test_refuses_unowned_or_invalid_selection_before_minting(
    signing, monkeypatch, installation, repository
):
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(GitHubError):
        await signing[0].issue(
            user_access(), "SYNTHETIC-USER-TOKEN", installation, repository
        )
    post.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"repositories": [{"id": 789}, {"id": 999}]},
        {
            "permissions": {
                "contents": "write",
                "pull_requests": "write",
                "issues": "write",
            }
        },
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"token": "bad\ntoken"},
        {"expires_at": "not-a-date"},
    ],
)
async def test_rejects_overbroad_or_invalid_credential(signing, monkeypatch, change):
    body = response_body() | change
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(return_value=httpx.Response(201, json=body)),
    )
    with pytest.raises(GitHubError) as raised:
        await signing[0].issue(user_access(), "SYNTHETIC-USER-TOKEN", 456, 789)
    assert "SYNTHETIC" not in str(raised.value)


async def test_remote_errors_do_not_expose_tokens_or_response_bodies(
    signing, monkeypatch
):
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(
            return_value=httpx.Response(
                403, text=json.dumps({"secret": "SYNTHETIC-SECRET"})
            )
        ),
    )
    with pytest.raises(GitHubError) as raised:
        await signing[0].issue(user_access(), "SYNTHETIC-USER-TOKEN", 456, 789)
    assert "SYNTHETIC" not in str(raised.value)


def test_invalid_key_fails_without_key_material(tmp_path):
    path = tmp_path / "invalid.pem"
    path.write_text("SYNTHETIC-INVALID-KEY")
    with pytest.raises(ValueError, match="could not be loaded"):
        GitHubInstallationCredentials.from_file("example-client", str(path))


@pytest.mark.parametrize(
    "permissions", [{"pull": True}, {"triage": True}, {}, {"push": "true"}]
)
async def test_read_only_repository_cannot_mint_write_token(
    signing, monkeypatch, permissions
):
    github = user_access(permissions)
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(GitHubError, match="needs write access"):
        await signing[0].issue(github, "SYNTHETIC", 456, 789)
    post.assert_not_called()


@pytest.mark.parametrize("status", [204, 401, 404, 422])
async def test_repository_revocation_is_idempotent(monkeypatch, status):
    request = AsyncMock(return_value=httpx.Response(status))
    monkeypatch.setattr(httpx.AsyncClient, "delete", request)
    await GitHubInstallationCredentials.revoke("SYNTHETIC-REPOSITORY")
    assert request.call_args.args == ("https://api.github.com/installation/token",)


@pytest.mark.parametrize("status", [429, 500])
async def test_transient_token_issue_is_retryable(signing, monkeypatch, status):
    from_error = httpx.Response(status)
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=from_error))
    with pytest.raises(GitHubUnavailableError):
        await signing[0].issue(user_access(), "SYNTHETIC-USER", 456, 789)


async def test_rejected_minted_scope_is_revoked(signing, monkeypatch):
    body = response_body()
    body["permissions"]["contents"] = "read"
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(return_value=httpx.Response(201, json=body)),
    )
    with pytest.raises(GitHubError):
        await signing[0].issue(user_access(), "SYNTHETIC-USER", 456, 789)
    httpx.AsyncClient.delete.assert_awaited_once()
    assert (
        httpx.AsyncClient.delete.call_args.kwargs["headers"]["Authorization"]
        == "Bearer SYNTHETIC-INSTALLATION-TOKEN"
    )


@pytest.mark.parametrize(
    "headers,body,retryable",
    [
        ({}, {"message": "Organization access refused"}, False),
        ({"x-ratelimit-remaining": "0"}, {}, True),
        ({"Retry-After": "30"}, {}, True),
        ({}, {"message": "You have exceeded a secondary rate limit"}, True),
    ],
)
async def test_only_rate_limited_403_is_retryable(
    signing, monkeypatch, headers, body, retryable
):
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(return_value=httpx.Response(403, headers=headers, json=body)),
    )
    with pytest.raises(GitHubError) as raised:
        await signing[0].issue(user_access(), "SYNTHETIC-USER", 456, 789)
    assert isinstance(raised.value, GitHubUnavailableError) == retryable


async def test_mint_asks_for_several_repositories_and_the_given_permissions(
    signing, monkeypatch
):
    issuer, _ = signing
    sent = {}

    async def post(_client, url, **kwargs):
        sent.update(kwargs["json"])
        return httpx.Response(
            201,
            json=response_body()
            | {
                "permissions": {
                    "contents": "read",
                    "pull_requests": "read",
                    "metadata": "read",
                },
                "repositories": [{"id": 790}, {"id": 789}],
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    token = await issuer.mint(
        456, [789, 790], {"contents": "read", "pull_requests": "read"}
    )
    assert sent == {
        "repository_ids": [789, 790],
        "permissions": {"contents": "read", "pull_requests": "read"},
    }
    assert token.repository_ids == [789, 790]
    assert token.token not in repr(token)


@pytest.mark.parametrize(
    ("repositories", "permissions"),
    [
        ([], {"contents": "read"}),
        (list(range(1, 502)), {"contents": "read"}),
        ([789, 789], {"contents": "read"}),
        ([789], {}),
        ([789], {"workflows": "write"}),
        ([789], {"contents": "admin"}),
    ],
)
async def test_mint_refuses_a_request_it_must_not_make(
    signing, monkeypatch, repositories, permissions
):
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(GitHubError):
        await signing[0].mint(456, repositories, permissions)
    post.assert_not_called()


async def test_mint_refuses_a_token_that_reaches_another_level(signing, monkeypatch):
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(return_value=httpx.Response(201, json=response_body())),
    )
    with pytest.raises(GitHubError, match="invalid repository credential"):
        await signing[0].mint(456, [789], {"contents": "read", "pull_requests": "read"})


def installation_body(**permissions: str) -> dict:
    return {
        "id": 456,
        "account": {"login": "example-org", "id": 1},
        "html_url": "https://github.com/organizations/example-org/settings/installations/456",
        "permissions": {"metadata": "read", **permissions},
    }


async def test_reads_what_an_installation_accepted_as_the_app(signing, monkeypatch):
    issuer, key = signing

    async def get(_client, url, **kwargs):
        assert url == "https://api.github.com/app/installations/456"
        assertion = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        jwt.decode(
            assertion, key.public_key(), algorithms=["RS256"], issuer="example-client"
        )
        return httpx.Response(
            200, json=installation_body(contents="write", issues="write")
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    installation = await issuer.installation(456)
    assert installation.permissions == {
        "metadata": "read",
        "contents": "write",
        "issues": "write",
    }
    assert installation.account == "example-org"
    assert installation.html_url.endswith("/settings/installations/456")


@pytest.mark.parametrize(
    "response,retryable",
    [
        (httpx.Response(404, json={"message": "Not Found"}), False),
        (httpx.Response(200, json={"id": 456}), False),
        (
            httpx.Response(
                200, json={"id": 456, "permissions": {}, "account": {"login": ""}}
            ),
            False,
        ),
        (httpx.Response(200, text="not json"), False),
        (httpx.Response(500), True),
        (httpx.Response(429), True),
    ],
    ids=[
        "gone",
        "no-permissions",
        "empty-login",
        "not-json",
        "server-error",
        "rate-limited",
    ],
)
async def test_an_installation_github_will_not_describe_is_refused(
    signing, monkeypatch, response, retryable
):
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
    with pytest.raises(GitHubError) as raised:
        await signing[0].installation(456)
    assert isinstance(raised.value, GitHubUnavailableError) == retryable


@pytest.mark.parametrize(
    "html_url",
    ["http://github.com/settings/installations/456", "javascript:alert(1)"],
    ids=["http", "javascript"],
)
async def test_an_installation_with_a_non_https_url_drops_the_url(
    signing, monkeypatch, html_url
):
    body = installation_body(contents="read")
    body["html_url"] = html_url
    monkeypatch.setattr(
        httpx.AsyncClient, "get", AsyncMock(return_value=httpx.Response(200, json=body))
    )
    installation = await signing[0].installation(456)
    assert installation.html_url is None


@pytest.mark.parametrize("installation_id", [0, -1, True])
async def test_an_invalid_installation_is_not_asked_about(
    signing, monkeypatch, installation_id
):
    get = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    with pytest.raises(GitHubError):
        await signing[0].installation(installation_id)
    get.assert_not_called()


@pytest.mark.parametrize(
    "owner,named,settings_url",
    [
        (
            {"login": "example-org", "type": "Organization"},
            "example-org",
            "https://github.com/organizations/example-org/settings/apps/example-switch",
        ),
        (
            {"login": "example-user", "type": "User"},
            "example-user",
            "https://github.com/settings/apps/example-switch",
        ),
        ({"slug": "example-enterprise", "name": "Example"}, None, None),
        ({"login": "", "type": "Organization"}, None, None),
        (None, None, None),
    ],
    ids=["organization", "user", "enterprise", "empty-login", "no-owner"],
)
async def test_reads_what_the_app_asks_for_and_where_its_owner_changes_it(
    signing, monkeypatch, owner, named, settings_url
):
    issuer, key = signing

    async def get(_client, url, **kwargs):
        assert url == "https://api.github.com/app"
        assertion = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        jwt.decode(
            assertion, key.public_key(), algorithms=["RS256"], issuer="example-client"
        )
        return httpx.Response(
            200,
            json={
                "slug": "example-switch",
                "owner": owner,
                "permissions": {"metadata": "read", "contents": "write", "odd": 7},
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    app = await issuer.app()
    assert app.permissions == {"metadata": "read", "contents": "write"}
    assert app.owner == named
    assert app.settings_url == settings_url


@pytest.mark.parametrize(
    "response,retryable",
    [
        (httpx.Response(401, json={"message": "Bad credentials"}), False),
        (httpx.Response(200, json={"slug": "example-switch"}), False),
        (httpx.Response(200, json={"permissions": {}, "slug": ""}), False),
        (httpx.Response(200, text="not json"), False),
        (httpx.Response(502), True),
        (httpx.Response(429), True),
    ],
    ids=[
        "refused",
        "no-permissions",
        "no-slug",
        "not-json",
        "server-error",
        "rate-limited",
    ],
)
async def test_an_app_github_will_not_describe_is_refused(
    signing, monkeypatch, response, retryable
):
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
    with pytest.raises(GitHubError) as raised:
        await signing[0].app()
    assert isinstance(raised.value, GitHubUnavailableError) == retryable


async def test_an_app_read_that_cannot_reach_github_is_retryable(signing, monkeypatch):
    monkeypatch.setattr(
        httpx.AsyncClient, "get", AsyncMock(side_effect=httpx.ConnectError("down"))
    )
    with pytest.raises(GitHubUnavailableError):
        await signing[0].app()
