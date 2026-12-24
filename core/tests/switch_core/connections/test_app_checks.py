"""Which refusal a vendor chose, read as whether an app's values belong together."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from switch_core.connections.app_checks import (
    VendorUnreachableError,
    check_github_app,
    check_oauth_client,
    github_optional_permissions,
    github_permissions_needed,
)
from switch_core.connections.app_credentials import AppValues
from switch_core.connections.loader import CATALOG, ConnectionDefinition
from tests.switch_core.connections.test_loader import CHOICES_ENTRY, STATIC_ENTRY

REDIRECT = "https://switch.example.test/gateway/service-connections/google-workspace/flows/callback"
GOOGLE = CATALOG["google-workspace"].definition
GITHUB = CATALOG["github"].definition
SALESFORCE = CATALOG["salesforce"].definition
INTROSPECTED = ConnectionDefinition.model_validate(
    yaml.safe_load(
        STATIC_ENTRY.replace(
            "    token_url: https://auth.example.test/token\n",
            "    token_url: https://auth.example.test/token\n"
            "    introspection_url: https://auth.example.test/introspect\n",
        )
    )
)


def _http(status: int, body: object) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _google(secret: str = "example-secret-0000") -> AppValues:
    return AppValues("example-client-id", {}, {"client_secret": secret})


class TestOAuthClient:
    @pytest.mark.parametrize(
        ("status", "error", "ok", "says", "field"),
        [
            (400, "invalid_grant", True, "accepts this client ID and secret", None),
            (401, "invalid_client", False, "doesn't recognise", "client_secret"),
            (400, "unauthorized_client", False, "doesn't recognise", "client_secret"),
            (400, "redirect_uri_mismatch", False, REDIRECT, None),
            (400, "something_new", False, "something_new", None),
        ],
    )
    async def test_reads_googles_refusal(
        self, status: int, error: str, ok: bool, says: str, field: str | None
    ) -> None:
        result = await check_oauth_client(
            _http(status, {"error": error}), GOOGLE, _google(), REDIRECT
        )
        [check] = result.checks
        assert (check.ok, check.field) == (ok, field)
        assert says in check.message

    @pytest.mark.parametrize(
        ("status", "body", "ok", "says", "field"),
        [
            # Salesforce's answer to a right client id and secret.
            (
                400,
                {"error": "unsupported_token_type"},
                True,
                "accepts this client ID and secret",
                None,
            ),
            # RFC 7662's.
            (200, {"active": False}, True, "accepts this client ID and secret", None),
            (
                401,
                {"error": "invalid_client"},
                False,
                "doesn't recognise",
                "client_secret",
            ),
            (
                400,
                {"error": "invalid_client_id"},
                False,
                "doesn't recognise",
                "client_secret",
            ),
            # What the token endpoint answers whatever the client proves nothing.
            (400, {"error": "unknown_error"}, False, "unknown_error", None),
            (200, {"active": True}, False, "HTTP 200", None),
        ],
    )
    async def test_asks_at_introspection_where_the_entry_names_it(
        self, status: int, body: object, ok: bool, says: str, field: str | None
    ) -> None:
        asked: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            asked.append(request)
            return httpx.Response(status, json=body)

        result = await check_oauth_client(
            httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            INTROSPECTED,
            _google(),
            REDIRECT,
        )
        [check] = result.checks
        assert (check.ok, check.field) == (ok, field)
        assert says in check.message
        [request] = asked
        assert str(request.url) == "https://auth.example.test/introspect"
        form = parse_qs(request.content.decode())
        assert form["token"] == ["switch-connector-app-check"]
        assert "grant_type" not in form and "code" not in form

    @pytest.mark.parametrize(
        ("status", "error", "ok", "says"),
        [
            (400, "unsupported_token_type", True, "accepts this client ID and secret"),
            (401, "invalid_client", False, "doesn't recognise"),
            (400, "unknown_error", False, "unknown_error"),
        ],
    )
    async def test_asks_salesforce_at_introspection(
        self, status: int, error: str, ok: bool, says: str
    ) -> None:
        asked: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            asked.append(request)
            return httpx.Response(status, json={"error": error})

        result = await check_oauth_client(
            httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            SALESFORCE,
            _google(),
            REDIRECT,
        )
        [check] = result.checks
        assert check.ok is ok
        assert says in check.message
        if ok:
            assert SALESFORCE.auth.oauth is not None
            assert check.note == SALESFORCE.auth.oauth.unchecked
        assert [str(request.url) for request in asked] == [
            "https://login.salesforce.com/services/oauth2/introspect"
        ]

    async def test_a_client_at_several_sites_is_asked_at_the_first(self) -> None:
        seen: list[str] = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(400, json={"error": "invalid_grant"})

        definition = ConnectionDefinition.model_validate(
            yaml.safe_load(
                CHOICES_ENTRY.replace(
                    "    registration: dynamic\n",
                    "    registration: static\n"
                    "    client_settings: EXAMPLE\n"
                    "    authorization_url: https://auth.{site}/authorize\n"
                    "    token_url: https://auth.{site}/token\n",
                )
            )
        )
        result = await check_oauth_client(
            httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            definition,
            _google(),
            REDIRECT,
        )
        [check] = result.checks
        assert check.ok
        assert seen == ["https://auth.example.test/token"]
        assert check.note == (
            "Checked at Example site example.test only: confirm the client works "
            "at the others."
        )

    async def test_unreachable_is_its_own_answer(self) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("unreachable", request=request)

        with pytest.raises(VendorUnreachableError, match="Couldn't reach"):
            await check_oauth_client(
                httpx.AsyncClient(transport=httpx.MockTransport(handle)),
                GOOGLE,
                _google(),
                REDIRECT,
            )

    async def test_the_secret_is_sent_only_to_the_token_endpoint(self) -> None:
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(400, json={"error": "invalid_grant"})

        await check_oauth_client(
            httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            GOOGLE,
            _google(),
            REDIRECT,
        )
        [request] = seen
        assert str(request.url) == "https://oauth2.googleapis.com/token"


def _github_values(key: rsa.RSAPrivateKey) -> AppValues:
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return AppValues(
        "example-client-id",
        {},
        {"client_secret": "example-secret-0000", "private_key": pem},
    )


def _github(app: tuple[int, object], exchange: object) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app":
            return httpx.Response(app[0], json=app[1])
        return httpx.Response(200, json=exchange)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _app(permissions: dict[str, str]) -> tuple[int, object]:
    return (
        200,
        {
            "slug": "example-app",
            "client_id": "example-client-id",
            "permissions": permissions,
        },
    )


class TestGitHubApp:
    KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    PERMISSIONS = {
        "contents": "write",
        "pull_requests": "write",
        "issues": "write",
        "metadata": "read",
    }
    APP = _app(PERMISSIONS)

    async def test_a_right_app_answers_its_slug(self) -> None:
        result = await check_github_app(
            _github(self.APP, {"error": "bad_verification_code"}),
            GITHUB,
            _github_values(self.KEY),
        )
        assert result.ok
        # Switch keeps what GitHub answered, to know later what agents can do.
        assert result.settings == {
            "slug": "example-app",
            "permissions": self.PERMISSIONS,
        }
        assert [check.name for check in result.checks] == [
            "private_key",
            "permissions",
            "client_secret",
        ]
        assert result.checks[1].message == (
            "The App has the repository permissions agents are granted: "
            "Contents (Read and write), Pull requests (Read and write), and "
            "Issues (Read and write) where an installation accepted it."
        )

    async def test_an_app_without_issues_passes_saying_agents_work_without_them(
        self,
    ) -> None:
        """Issues is optional: tokens are made without it, so every grant
        still works, and the check says what adding it would give."""
        permissions = {"contents": "write", "pull_requests": "write"}
        result = await check_github_app(
            _github(_app(permissions), {"error": "bad_verification_code"}),
            GITHUB,
            _github_values(self.KEY),
        )
        assert result.ok
        check = result.checks[1]
        assert (check.name, check.ok) == ("permissions", True)
        assert check.message == (
            "The App has the repository permissions agents are granted: "
            "Contents (Read and write), Pull requests (Read and write). Agents "
            "also use, where an installation accepted it: Issues needs Read and "
            "write, and it has no access; until the App has it, agents work "
            "without it. Add it in the App's settings, under Permissions & "
            "events; every account that installed the App is then asked to "
            "accept the change."
        )

    async def test_an_app_with_issues_read_only_says_agents_get_no_more(
        self,
    ) -> None:
        permissions = {"contents": "write", "pull_requests": "write", "issues": "read"}
        result = await check_github_app(
            _github(_app(permissions), {"error": "bad_verification_code"}),
            GITHUB,
            _github_values(self.KEY),
        )
        assert result.ok
        assert result.checks[1].message == (
            "The App has the repository permissions agents are granted: "
            "Contents (Read and write), Pull requests (Read and write). Agents "
            "also use, where an installation accepted it: Issues needs Read and "
            "write, and it has Read-only; until the App has more, agents get no "
            "more than that. Change it in the App's settings, under Permissions & "
            "events; every account that installed the App is then asked to "
            "accept the change."
        )

    async def test_a_wrong_secret(self) -> None:
        result = await check_github_app(
            _github(self.APP, {"error": "incorrect_client_credentials"}),
            GITHUB,
            _github_values(self.KEY),
        )
        failure = result.first_failure()
        assert failure is not None and failure.field == "client_secret"

    async def test_a_key_github_refuses(self) -> None:
        result = await check_github_app(
            _github((401, {"message": "no"}), {}), GITHUB, _github_values(self.KEY)
        )
        failure = result.first_failure()
        assert failure is not None and failure.field == "private_key"

    async def test_a_key_of_another_app(self) -> None:
        result = await check_github_app(
            _github((200, {"slug": "other", "client_id": "other-client"}), {}),
            GITHUB,
            _github_values(self.KEY),
        )
        failure = result.first_failure()
        assert failure is not None and failure.field == "client_id"

    async def test_a_key_too_short_is_refused_before_asking(self) -> None:
        short = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        result = await check_github_app(
            _github(self.APP, {}), GITHUB, _github_values(short)
        )
        failure = result.first_failure()
        assert failure is not None and "2048" in failure.message

    async def test_an_app_short_of_a_permission_agents_read_with_fails(
        self,
    ) -> None:
        """It can serve no grant: even a read grant's token would fail."""
        result = await check_github_app(
            _github(
                _app({"contents": "read", "metadata": "read"}),
                {"error": "bad_verification_code"},
            ),
            GITHUB,
            _github_values(self.KEY),
        )
        failure = result.first_failure()
        assert failure is not None
        assert (failure.name, failure.field) == ("permissions", None)
        assert failure.message == (
            "The App lacks repository permissions agents need to read: Pull "
            "requests needs Read-only, and it has no access. For agents to write "
            "as well: Contents needs Read and write, and it has Read-only; Pull "
            "requests needs Read and write, and it has no access. Agents also use, "
            "where an installation accepted it: Issues needs Read and write, and "
            "it has no access; until the App has it, agents work without it. Change "
            "them in the App's settings, under Permissions & events; every account "
            "that installed the App is then asked to accept the change."
        )
        # The secret is still checked, so one save says everything wrong.
        assert result.checks[-1].name == "client_secret" and result.checks[-1].ok

    async def test_an_app_that_can_only_read_passes_saying_so(self) -> None:
        """Agents read through it; a write grant on it is refused."""
        permissions = {"contents": "read", "pull_requests": "read"}
        result = await check_github_app(
            _github(_app(permissions), {"error": "bad_verification_code"}),
            GITHUB,
            _github_values(self.KEY),
        )
        assert result.ok
        check = result.checks[1]
        assert (check.name, check.ok, check.field) == ("permissions", True, None)
        assert check.message == (
            "The App has the repository permissions agents need to read, but not "
            "to write: Contents needs Read and write, and it has Read-only; Pull "
            "requests needs Read and write, and it has Read-only. Agents can only "
            "read through it, and a write grant is refused. Agents also use, where "
            "an installation accepted it: Issues needs Read and write, and it has "
            "no access; until the App has it, agents work without it. To let them "
            "write, change them in the App's settings, under Permissions & events; "
            "every account that installed the App is then asked to accept the "
            "change."
        )
        assert result.settings == {"slug": "example-app", "permissions": permissions}

    async def test_short_of_one_write_permission_names_that_one(self) -> None:
        result = await check_github_app(
            _github(
                _app({"contents": "write", "pull_requests": "read"}),
                {"error": "bad_verification_code"},
            ),
            GITHUB,
            _github_values(self.KEY),
        )
        assert result.ok
        assert (
            "to write: Pull requests needs Read and write, and it has Read-only."
            in (result.checks[1].message)
        )

    async def test_more_than_the_catalog_asks_for_is_enough(self) -> None:
        result = await check_github_app(
            _github(
                _app(
                    {"contents": "admin", "pull_requests": "write", "issues": "write"}
                ),
                {"error": "bad_verification_code"},
            ),
            GITHUB,
            _github_values(self.KEY),
        )
        assert result.ok


def test_the_app_must_have_the_most_any_access_level_asks_for() -> None:
    assert github_permissions_needed(GITHUB) == {
        "contents": "write",
        "pull_requests": "write",
    }


def test_the_app_should_have_the_most_any_level_asks_for_optionally() -> None:
    assert github_optional_permissions(GITHUB) == {"issues": "write"}
