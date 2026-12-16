"""What the installer does with what Slack sends back, including when it lies.

The install endpoints are the only ones in the system a stranger can reach
with no credential at all, so the interesting cases here are the hostile and
the malformed ones rather than the happy path.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import aiohttp
import pytest
from slack_sdk.web.async_client import AsyncWebClient

from switch_core.bridges.collaboration.install import (
    PUBLIC_PATH_PREFIX,
    InstallGrant,
    MessagingInstallerRegistry,
    MessagingInstallError,
    WebhookAuthenticityError,
    WebhookEndpoint,
    WebhookPayloadError,
    events_path,
    notifications_path,
    oauth_callback_path,
    public_url,
)
from switch_core.bridges.collaboration.slack.adapter import SlackConnectionConfig
from switch_core.bridges.collaboration.slack.install import (
    BOT_SCOPES,
    SlackAppInstaller,
)

_SIGNING_SECRET = "test-signing-secret"


@pytest.fixture
def installer() -> SlackAppInstaller:
    return SlackAppInstaller(
        client_id="1234.5678",
        client_secret="test-client-secret",
        signing_secret=_SIGNING_SECRET,
    )


def _sign(body: bytes, timestamp: str) -> str:
    digest = hmac.new(
        _SIGNING_SECRET.encode(),
        b"v0:" + timestamp.encode() + b":" + body,
        hashlib.sha256,
    ).hexdigest()
    return f"v0={digest}"


def _signed_headers(body: bytes, *, age_seconds: int = 0) -> dict[str, str]:
    timestamp = str(int(time.time()) - age_seconds)
    return {
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": _sign(body, timestamp),
    }


class TestAuthorizeUrl:
    def test_it_carries_the_state_and_redirect_unchanged(
        self, installer: SlackAppInstaller
    ) -> None:
        redirect = public_url("https://switch.example", oauth_callback_path("slack"))
        url = installer.authorize_url(state="opaque-state", redirect_uri=redirect)

        assert url.startswith("https://slack.com/oauth/v2/authorize?")
        assert "state=opaque-state" in url
        assert (
            "redirect_uri=https%3A%2F%2Fswitch.example%2Fmessaging%2Fslack%2Foauth%2Fcallback"
            in url
        )

    def test_it_asks_for_every_scope_the_bot_needs(
        self, installer: SlackAppInstaller
    ) -> None:
        url = installer.authorize_url(state="s", redirect_uri="https://x.example/cb")
        for scope in BOT_SCOPES:
            assert scope.replace(":", "%3A") in url


class TestWebhookVerification:
    async def test_a_correctly_signed_body_passes(
        self, installer: SlackAppInstaller
    ) -> None:
        body = b'{"type":"event_callback","team_id":"T1"}'
        await installer.verify_webhook(
            endpoint="events", query={}, headers=_signed_headers(body), body=body
        )

    async def test_a_tampered_body_is_refused(
        self, installer: SlackAppInstaller
    ) -> None:
        body = b'{"type":"event_callback","team_id":"T1"}'
        headers = _signed_headers(body)
        with pytest.raises(WebhookAuthenticityError):
            await installer.verify_webhook(
                endpoint="events", query={}, headers=headers, body=body + b" "
            )

    async def test_an_old_signature_is_refused(
        self, installer: SlackAppInstaller
    ) -> None:
        """Replay window. A capture stays valid forever without it."""
        body = b'{"team_id":"T1"}'
        with pytest.raises(WebhookAuthenticityError):
            await installer.verify_webhook(
                endpoint="events",
                query={},
                headers=_signed_headers(body, age_seconds=60 * 10),
                body=body,
            )

    async def test_missing_headers_are_refused_rather_than_skipped(
        self, installer: SlackAppInstaller
    ) -> None:
        with pytest.raises(WebhookAuthenticityError):
            await installer.verify_webhook(
                endpoint="events", query={}, headers={}, body=b"{}"
            )

    async def test_a_nonnumeric_timestamp_is_a_bad_signature_not_a_crash(
        self, installer: SlackAppInstaller
    ) -> None:
        """Reachable by anyone who finds the URL.

        The verifier calls `int()` on the header, so without the guard this
        unauthenticated input is a 500 and a traceback per request rather than
        a 401.
        """
        body = b"{}"
        with pytest.raises(WebhookAuthenticityError):
            await installer.verify_webhook(
                endpoint="events",
                query={},
                headers={
                    "X-Slack-Request-Timestamp": "not-a-number",
                    "X-Slack-Signature": "v0=deadbeef",
                },
                body=body,
            )

    async def test_header_case_does_not_matter(
        self, installer: SlackAppInstaller
    ) -> None:
        body = b'{"team_id":"T1"}'
        headers = {k.lower(): v for k, v in _signed_headers(body).items()}
        await installer.verify_webhook(
            endpoint="events", query={}, headers=headers, body=body
        )


class TestRedeem:
    async def _redeem_returning(
        self, monkeypatch: pytest.MonkeyPatch, installer: SlackAppInstaller, response
    ) -> InstallGrant:
        async def fake(self, **kwargs):  # noqa: ANN001, ANN202
            return response

        monkeypatch.setattr(AsyncWebClient, "oauth_v2_access", fake)
        return await installer.redeem(code="c", redirect_uri="https://x.example/cb")

    async def test_a_good_grant_becomes_the_few_things_we_keep(
        self, installer: SlackAppInstaller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        grant = await self._redeem_returning(
            monkeypatch,
            installer,
            {
                "ok": True,
                "access_token": "xoxb-granted",
                "scope": "chat:write,commands",
                "team": {"id": "T123", "name": "Acme"},
            },
        )
        assert grant == InstallGrant(
            external_workspace_id="T123",
            workspace_name="Acme",
            bot_token="xoxb-granted",
            scopes="chat:write,commands",
            platform_data={},
        )

    async def test_a_workspace_with_no_name_falls_back_to_its_id(
        self, installer: SlackAppInstaller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The name is only ever a label, so its absence is not a failure."""
        grant = await self._redeem_returning(
            monkeypatch,
            installer,
            {
                "ok": True,
                "access_token": "xoxb-granted",
                "scope": "chat:write",
                "team": {"id": "T123"},
            },
        )
        assert grant.workspace_name == "T123"

    async def test_a_two_hundred_saying_not_ok_is_still_a_failure(
        self, installer: SlackAppInstaller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Slack answers 200 with `ok: false` for most refusals."""
        with pytest.raises(MessagingInstallError, match="invalid_code"):
            await self._redeem_returning(
                monkeypatch, installer, {"ok": False, "error": "invalid_code"}
            )

    async def test_an_org_wide_install_is_refused_with_a_reason(
        self, installer: SlackAppInstaller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It has an enterprise id and no single workspace id to be unique on."""
        with pytest.raises(MessagingInstallError, match="org-wide"):
            await self._redeem_returning(
                monkeypatch,
                installer,
                {
                    "ok": True,
                    "access_token": "xoxb-granted",
                    "is_enterprise_install": True,
                    "enterprise": {"id": "E1"},
                    "team": None,
                },
            )

    async def test_a_grant_with_no_workspace_is_refused(
        self, installer: SlackAppInstaller, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(MessagingInstallError, match="nothing to record"):
            await self._redeem_returning(
                monkeypatch, installer, {"ok": True, "access_token": "xoxb-granted"}
            )


class TestRevoke:
    @pytest.mark.parametrize(
        "failure",
        [aiohttp.ClientConnectionError("connection refused"), TimeoutError()],
    )
    async def test_slack_out_of_reach_is_an_install_error(
        self,
        installer: SlackAppInstaller,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
    ) -> None:
        """So a caller can tell the approver to try again, not answer 500."""

        async def fake(self, **kwargs):  # noqa: ANN001, ANN202
            raise failure

        monkeypatch.setattr(AsyncWebClient, "auth_revoke", fake)
        with pytest.raises(MessagingInstallError, match="Could not reach Slack"):
            await installer.revoke(bot_token="xoxb-granted", external_workspace_id="T1")


class TestParsingAWebhook:
    """Turning three differently-shaped bodies into what Socket Mode delivers.

    The comparison that matters is not with Slack's documentation but with the
    socket transport: `dispatch_event` is shared, so anything parsed into a
    different shape here is a bridge that behaves differently depending on
    which Slack app its token came from.
    """

    def test_an_event_callback_becomes_the_socket_mode_envelope(
        self, installer: SlackAppInstaller
    ) -> None:
        body = json.dumps(
            {
                "type": "event_callback",
                "team_id": "T1",
                "event": {"type": "message", "text": "hello"},
            }
        ).encode()

        parsed = installer.parse_webhook(
            endpoint="events", headers={}, body=body, query={}
        )[0]

        assert parsed.envelope_type == "events_api"
        assert parsed.handshake is None
        # The whole envelope, not the inner event: `dispatch_event` reads
        # `payload["event"]` out of it, exactly as Socket Mode hands it over.
        assert parsed.payload["event"] == {"type": "message", "text": "hello"}
        assert parsed.payload["team_id"] == "T1"

    def test_a_url_verification_is_answered_and_not_dispatched(
        self, installer: SlackAppInstaller
    ) -> None:
        """Slack proving the URL at the moment it is saved.

        It arrives before any workspace has installed anything, so a handshake
        that had to resolve a tenant could never be answered — which would mean
        the Request URL could not be saved at all.
        """
        body = json.dumps({"type": "url_verification", "challenge": "abc123"}).encode()

        parsed = installer.parse_webhook(
            endpoint="events", headers={}, body=body, query={}
        )[0]

        assert parsed.handshake == "abc123"

    def test_a_url_verification_with_nothing_to_echo_is_refused(
        self, installer: SlackAppInstaller
    ) -> None:
        with pytest.raises(WebhookPayloadError, match="challenge"):
            installer.parse_webhook(
                endpoint="events",
                headers={},
                body=b'{"type":"url_verification"}',
                query={},
            )

    def test_a_slash_command_is_its_form_fields(
        self, installer: SlackAppInstaller
    ) -> None:
        body = urlencode(
            {"command": "/agents-status", "text": "", "team_id": "T1", "user_id": "U1"}
        ).encode()

        parsed = installer.parse_webhook(
            endpoint="commands", headers={}, body=body, query={}
        )[0]

        assert parsed.envelope_type == "slash_commands"
        assert parsed.payload["command"] == "/agents-status"
        # A string, not a one-element list: the adapter reads these the way
        # Socket Mode delivers them.
        assert parsed.payload["text"] == ""

    def test_an_interaction_is_unwrapped_from_its_payload_field(
        self, installer: SlackAppInstaller
    ) -> None:
        inner = {"type": "block_actions", "team": {"id": "T1"}}
        body = urlencode({"payload": json.dumps(inner)}).encode()

        parsed = installer.parse_webhook(
            endpoint="interactive", headers={}, body=body, query={}
        )[0]

        assert parsed.envelope_type == "interactive"
        assert parsed.payload == inner

    def test_an_interaction_with_no_payload_field_is_refused(
        self, installer: SlackAppInstaller
    ) -> None:
        with pytest.raises(WebhookPayloadError, match="payload"):
            installer.parse_webhook(
                endpoint="interactive", headers={}, body=b"other=1", query={}
            )

    def test_an_event_callback_carries_slacks_own_event_id(
        self, installer: SlackAppInstaller
    ) -> None:
        """The id is the only thing two copies of one event have in common.

        The payload of a retry is byte-identical to the original, so without
        this nothing downstream could tell a re-send from somebody saying the
        same words twice.
        """
        body = json.dumps(
            {"type": "event_callback", "team_id": "T1", "event_id": "Ev123"}
        ).encode()

        parsed = installer.parse_webhook(
            endpoint="events", headers={}, body=body, query={}
        )[0]

        assert parsed.external_event_id == "Ev123"

    @pytest.mark.parametrize(
        "envelope",
        [
            pytest.param({"type": "event_callback", "team_id": "T1"}, id="absent"),
            pytest.param(
                {"type": "event_callback", "team_id": "T1", "event_id": ""},
                id="empty",
            ),
            pytest.param(
                {"type": "event_callback", "team_id": "T1", "event_id": 7},
                id="not-a-string",
            ),
        ],
    )
    def test_an_event_callback_with_no_usable_id_deduplicates_by_nothing(
        self, installer: SlackAppInstaller, envelope: dict[str, object]
    ) -> None:
        """No id means dispatch it, never refuse it.

        An empty or missing `event_id` is not a reason to drop a real message
        from a customer's channel — it only means there is nothing to key a
        receipt on, so the event is handled the way an unnumbered one is.
        """
        parsed = installer.parse_webhook(
            endpoint="events",
            headers={},
            query={},
            body=json.dumps(envelope).encode(),
        )[0]

        assert parsed.external_event_id is None

    @pytest.mark.parametrize(
        ("endpoint", "body"),
        [
            pytest.param(
                "commands", urlencode({"team_id": "T1"}).encode(), id="command"
            ),
            pytest.param(
                "interactive",
                urlencode({"payload": json.dumps({"team": {"id": "T1"}})}).encode(),
                id="interaction",
            ),
        ],
    )
    def test_the_form_endpoints_carry_no_id_because_slack_sends_them_once(
        self, installer: SlackAppInstaller, endpoint: WebhookEndpoint, body: bytes
    ) -> None:
        """Slack retries neither, so there is nothing to deduplicate.

        A command and an interaction are a person waiting on a dialog. Slack
        sends each exactly once and puts no id on it.
        """
        parsed = installer.parse_webhook(
            endpoint=endpoint, headers={}, body=body, query={}
        )[0]

        assert parsed.external_event_id is None

    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            pytest.param({}, 0, id="first-delivery"),
            pytest.param({"x-slack-retry-num": "2"}, 2, id="second-retry"),
            pytest.param({"x-slack-retry-num": "nonsense"}, 0, id="unparseable"),
        ],
    )
    def test_the_retry_count_is_read_as_a_hint_and_never_as_a_decision(
        self,
        installer: SlackAppInstaller,
        headers: dict[str, str],
        expected: int,
    ) -> None:
        """Unsigned input, so a bad value must not be able to refuse an event.

        The retry header is outside the signature — which covers the body and
        the timestamp — so a garbled or forged one degrades to zero rather than
        raising. The worst a forgery achieves is a wrong number in a log line.
        """
        body = json.dumps(
            {"type": "event_callback", "team_id": "T1", "event_id": "Ev1"}
        ).encode()

        parsed = installer.parse_webhook(
            endpoint="events", headers=headers, body=body, query={}
        )[0]

        assert parsed.delivery_attempt == expected

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b"not json at all", id="not-json"),
            pytest.param(b"[1, 2, 3]", id="json-but-not-an-object"),
            pytest.param(b"", id="empty"),
        ],
    )
    def test_a_body_that_cannot_be_read_is_a_payload_error(
        self, installer: SlackAppInstaller, body: bytes
    ) -> None:
        """Verified, so it really is Slack. That makes it worth a loud error.

        A bad signature is the internet; a signed body this build cannot parse
        is either a Slack change or a bug of ours, and both want a log line
        rather than a shrug.
        """
        with pytest.raises(WebhookPayloadError):
            installer.parse_webhook(endpoint="events", headers={}, body=body, query={})


class TestWhichWorkspaceSentIt:
    """The one question that decides who the event belongs to."""

    def test_an_event_names_it_flat(self, installer: SlackAppInstaller) -> None:
        assert installer.workspace_of_event({"team_id": "T1"}) == "T1"

    def test_an_interaction_names_it_nested(self, installer: SlackAppInstaller) -> None:
        assert installer.workspace_of_event({"team": {"id": "T1"}}) == "T1"

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({}, id="absent"),
            pytest.param({"team_id": ""}, id="empty"),
            pytest.param({"team_id": 7}, id="not-a-string"),
            pytest.param({"team": "T1"}, id="team-not-an-object"),
        ],
    )
    def test_an_event_naming_none_is_refused_rather_than_guessed_at(
        self, installer: SlackAppInstaller, payload: dict[str, object]
    ) -> None:
        """There is no safe default. Any guess picks somebody's tenant."""
        with pytest.raises(WebhookPayloadError):
            installer.workspace_of_event(payload)


class TestConnectionConfig:
    def test_a_grant_renders_a_config_the_adapter_accepts(
        self, installer: SlackAppInstaller
    ) -> None:
        """The seam: after this an installed bridge is an ordinary bridge.

        Validated as-is, with nothing added. What the installer renders is what
        `register` is handed, so a rendering that only validates once the test
        has helped it along is a registration that fails in production.
        """
        rendered = installer.connection_config(
            InstallGrant(
                external_workspace_id="T123",
                workspace_name="Acme",
                bot_token="xoxb-granted",
                scopes="chat:write",
                platform_data={},
            )
        )
        config = SlackConnectionConfig.model_validate(rendered)
        assert config.bot_token == "xoxb-granted"
        assert config.workspace_id == "T123"
        assert config.event_delivery == "webhook"
        assert config.app_token is None


class TestDeliveryModeValidation:
    def test_socket_mode_without_an_app_token_is_refused(self) -> None:
        """The failure that otherwise reads as "Slack is quiet today"."""
        with pytest.raises(ValueError, match="app_token is required"):
            SlackConnectionConfig.model_validate(
                {"bot_token": "xoxb-x", "workspace_id": "T1"}
            )

    def test_a_webhook_bridge_with_an_app_token_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must be empty"):
            SlackConnectionConfig.model_validate(
                {
                    "bot_token": "xoxb-x",
                    "workspace_id": "T1",
                    "app_token": "xapp-x",
                    "event_delivery": "webhook",
                }
            )

    def test_the_hand_registered_shape_still_validates(self) -> None:
        config = SlackConnectionConfig.model_validate(
            {"bot_token": "xoxb-x", "app_token": "xapp-x", "workspace_id": "T1"}
        )
        assert config.event_delivery == "socket_mode"

    def test_the_registration_form_never_offers_the_delivery_mode(self) -> None:
        """It is not a question an operator filling that form can be asked."""
        assert (
            "event_delivery"
            not in SlackConnectionConfig.model_json_schema()["properties"]
        )


class TestRegistry:
    def test_an_unregistered_platform_says_what_to_do(self) -> None:
        registry = MessagingInstallerRegistry()
        with pytest.raises(MessagingInstallError, match="no slack app is registered"):
            registry.get("slack")

    def test_registering_twice_is_refused(self, installer: SlackAppInstaller) -> None:
        registry = MessagingInstallerRegistry()
        registry.register(installer)
        with pytest.raises(MessagingInstallError, match="already registered"):
            registry.register(installer)

    def test_a_registered_installer_comes_back(
        self, installer: SlackAppInstaller
    ) -> None:
        registry = MessagingInstallerRegistry()
        registry.register(installer)
        assert registry.get("slack") is installer
        assert registry.platforms() == ["slack"]


class TestPaths:
    def test_the_public_prefix_bypasses_bearer_auth(self) -> None:
        """Otherwise every Slack event is a 401 nobody sees."""
        from switch_core.bridges.agent.auth import PUBLIC_PATH_PREFIXES

        assert events_path("slack").startswith(PUBLIC_PATH_PREFIXES)

    def test_joining_an_origin_with_a_trailing_slash_does_not_double_it(self) -> None:
        """Slack compares the redirect byte for byte."""
        assert public_url(
            "https://switch.example/", oauth_callback_path("slack")
        ) == public_url("https://switch.example", oauth_callback_path("slack"))

    def test_the_notifications_path_is_scoped_to_its_own_platform(self) -> None:
        assert (
            notifications_path("slack") == f"{PUBLIC_PATH_PREFIX}/slack/notifications"
        )


class TestInstallerDefaults:
    """Behaviour `MessagingAppInstaller` gives every platform that has no
    per-install token to revoke and no refusal code worth translating —
    Slack's installer overrides neither."""

    async def test_releasing_a_workspace_is_a_no_op_with_no_per_install_token(
        self, installer: SlackAppInstaller
    ) -> None:
        assert await installer.release(external_workspace_id="T1") is None

    def test_a_refusal_is_reported_in_the_platforms_own_words_by_default(
        self, installer: SlackAppInstaller
    ) -> None:
        message = installer.describe_callback_error(
            error="access_denied", description=None
        )
        assert message == "slack reported: access_denied."
