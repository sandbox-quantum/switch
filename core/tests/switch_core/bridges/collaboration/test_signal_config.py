"""A Signal connection's settings in both modes, and the own-mode checks."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal.adapter import (
    SignalAdapter,
    SignalConnectionConfig,
)
from switch_core.bridges.collaboration.signal.config import parse_version
from switch_core.outbound import OutboundPolicy

from .signal_fakes import FakeSignalCli

ACI = "0b6c1a52-1d3c-4f0e-9a51-6f1b2a3c4d5e"
NUMBER = "+15550100001"
PRIVATE = OutboundPolicy.parse("signal-cli.test,127.0.0.0/8")
PUBLIC_ADDRESS = "93.184.215.14"


def own(**overrides: Any) -> dict[str, Any]:
    return {
        "event_delivery": "own_connection",
        "daemon_url": "http://127.0.0.1:8080",
        "daemon_secret": None,
        "account": NUMBER,
        **overrides,
    }


def shared(**overrides: Any) -> dict[str, Any]:
    return {"event_delivery": "shared", "account": ACI, **overrides}


class TestModes:
    def test_own_needs_a_daemon_address(self) -> None:
        with pytest.raises(ValidationError, match="daemon_url is required"):
            SignalConnectionConfig.model_validate(own(daemon_url=None))

    def test_shared_carries_no_daemon_address_or_secret(self) -> None:
        with pytest.raises(ValidationError, match="official Signal app"):
            SignalConnectionConfig.model_validate(shared(daemon_url="http://x.test"))
        with pytest.raises(ValidationError, match="official Signal app"):
            SignalConnectionConfig.model_validate(shared(daemon_secret="s"))

    def test_shared_names_its_account_by_aci(self) -> None:
        with pytest.raises(ValidationError, match="by ACI"):
            SignalConnectionConfig.model_validate(shared(account=NUMBER))

    @pytest.mark.parametrize("spelling", [ACI, ACI.upper(), ACI.replace("-", "")])
    def test_an_aci_is_accepted_with_or_without_dashes(self, spelling: str) -> None:
        assert (
            SignalConnectionConfig.model_validate(own(account=spelling)).account == ACI
        )
        assert (
            SignalConnectionConfig.model_validate(shared(account=spelling)).account
            == ACI
        )

    def test_an_own_accounts_number_comes_from_the_account(self) -> None:
        assert SignalConnectionConfig.model_validate(own()).number == NUMBER
        numberless = SignalConnectionConfig.model_validate(
            own(account=ACI, number=NUMBER)
        )
        assert numberless.number is None

    def test_the_mode_field_is_hidden_from_the_form(self) -> None:
        schema = SignalConnectionConfig.model_json_schema()
        assert "event_delivery" not in schema["properties"]
        assert "number" not in schema["properties"]
        assert schema["properties"]["daemon_secret"]["format"] == "password"
        assert set(schema["required"]) == {"daemon_url", "account"}

    @pytest.mark.parametrize(
        "url",
        [
            "signal-cli:8080",
            "http://x.test/api/v1/rpc",
            "http://user:pw@x.test",
            "http://x.test:99999",
        ],
    )
    def test_a_daemon_address_is_only_an_address(self, url: str) -> None:
        with pytest.raises(ValidationError):
            SignalConnectionConfig.model_validate(own(daemon_url=url))


class TestEarlierRelease:
    def test_old_settings_load_and_mark_it(self) -> None:
        old = SignalConnectionConfig.model_validate(
            {
                "daemon_url": "http://127.0.0.1:8080",
                "account": NUMBER,
                "allowed_senders": "+15550100002",
                "default_agent": "helper",
            }
        )
        assert old.pre_v5
        assert "allowed_senders" not in old.model_dump()

    def test_no_event_delivery_marks_it(self) -> None:
        assert SignalConnectionConfig.model_validate(
            {"daemon_url": "http://127.0.0.1:8080", "account": NUMBER}
        ).pre_v5

    def test_current_settings_do_not(self) -> None:
        stored = SignalConnectionConfig.model_validate(own()).model_dump(mode="json")
        assert not SignalConnectionConfig.model_validate(stored).pre_v5
        assert not SignalConnectionConfig.model_validate(shared()).pre_v5


class TestDeclarations:
    def test_own_claims_its_daemons_address_and_shared_claims_nothing(self) -> None:
        assert (
            SignalAdapter.claimed_workspace(
                own(daemon_url="HTTP://Signal.Example.com/")
            )
            == "signal-cli daemon http://signal.example.com:80"
        )
        assert SignalAdapter.claimed_workspace(shared()) is None

    def test_editable_keys(self) -> None:
        assert SignalAdapter.editable_config_keys(shared()) == frozenset()
        assert SignalAdapter.editable_config_keys(own()) == {
            "daemon_url",
            "daemon_secret",
            "account",
        }

    @pytest.mark.parametrize(
        "changes",
        [
            {"daemon_url": "https://elsewhere.example.com"},
            {"daemon_url": "http://127.0.0.1:8081"},
            {"daemon_url": "https://127.0.0.1:8080", "account": ACI},
        ],
    )
    def test_another_daemon_needs_the_secret_again(
        self, changes: dict[str, Any]
    ) -> None:
        assert "secret again" in (
            SignalAdapter.edit_needs_credentials(own(daemon_secret="kept"), changes)
            or ""
        )

    @pytest.mark.parametrize(
        ("current", "changes"),
        [
            (own(daemon_secret="kept"), {"daemon_url": "HTTP://127.0.0.1:8080/"}),
            (
                own(daemon_secret="kept"),
                {"daemon_url": "https://elsewhere.example.com", "daemon_secret": "new"},
            ),
            (
                own(daemon_secret="kept"),
                {"daemon_url": "http://127.0.0.1:8081", "daemon_secret": None},
            ),
            (own(daemon_secret="kept"), {"account": ACI}),
            (own(daemon_secret="kept"), {"daemon_url": "not an address"}),
            (own(), {"daemon_url": "https://elsewhere.example.com"}),
        ],
        ids=[
            "same-daemon",
            "new-secret",
            "secret-cleared",
            "account",
            "unparsed",
            "no-secret",
        ],
    )
    def test_an_edit_that_sends_the_kept_secret_nowhere_new_is_let_through(
        self, current: dict[str, Any], changes: dict[str, Any]
    ) -> None:
        assert SignalAdapter.edit_needs_credentials(current, changes) is None

    def test_only_an_own_daemon_is_an_outbound_url(self) -> None:
        assert SignalAdapter.outbound_urls(own()) == ["http://127.0.0.1:8080"]
        assert SignalAdapter.outbound_urls(shared()) == []

    def test_versions(self) -> None:
        assert parse_version("0.14.11") == (0, 14, 11)
        assert parse_version("0.14.11-SNAPSHOT") == (0, 14, 11)
        assert parse_version("unknown") == ()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeSignalCli:
    fake = FakeSignalCli()
    fake.add_account(ACI, NUMBER)

    def client(policy: OutboundPolicy, **kwargs: Any) -> httpx.AsyncClient:
        return fake.client(**kwargs)

    monkeypatch.setattr(daemon_module, "guarded_async_client", client)
    return fake


def own_with(fake: FakeSignalCli, **overrides: Any) -> dict[str, Any]:
    return own(daemon_secret=fake.secret, **overrides)


class TestVerifyOwn:
    async def test_a_good_daemon_with_the_account(self, fake: FakeSignalCli) -> None:
        await SignalAdapter.verify_credentials(own_with(fake), outbound_policy=PRIVATE)

    async def test_a_numberless_account_by_its_aci(self, fake: FakeSignalCli) -> None:
        bare = "44444444-5555-4666-8777-888888888888"
        fake.add_account(bare, None)
        await SignalAdapter.verify_credentials(
            own_with(fake, account=bare.replace("-", "")), outbound_policy=PRIVATE
        )

    async def test_an_account_the_daemon_lacks(self, fake: FakeSignalCli) -> None:
        with pytest.raises(BridgeCredentialError, match="has no Signal account"):
            await SignalAdapter.verify_credentials(
                own_with(fake, account="+15550100009"), outbound_policy=PRIVATE
            )

    async def test_too_old(self, fake: FakeSignalCli) -> None:
        fake.version = "0.14.10"
        with pytest.raises(BridgeCredentialError, match=r"0\.14\.11 or later"):
            await SignalAdapter.verify_credentials(
                own_with(fake), outbound_policy=PRIVATE
            )

    async def test_a_single_account_daemon(self, fake: FakeSignalCli) -> None:
        fake.multi_account = False
        with pytest.raises(BridgeCredentialError, match="started for one account"):
            await SignalAdapter.verify_credentials(
                own_with(fake), outbound_policy=PRIVATE
            )

    async def test_a_wrong_secret(self, fake: FakeSignalCli) -> None:
        with pytest.raises(BridgeCredentialError, match="refused the secret"):
            await SignalAdapter.verify_credentials(
                own(daemon_secret="wrong"), outbound_policy=PRIVATE
            )

    async def test_the_host_rule(self, fake: FakeSignalCli) -> None:
        fake.host_rule = True
        with pytest.raises(BridgeCredentialError, match="Host rule"):
            await SignalAdapter.verify_credentials(
                own_with(fake), outbound_policy=PRIVATE
            )

    async def test_a_private_host_the_operator_has_not_allowed(
        self, fake: FakeSignalCli
    ) -> None:
        with pytest.raises(BridgeCredentialError, match="won't connect"):
            await SignalAdapter.verify_credentials(
                own_with(fake), outbound_policy=OutboundPolicy.parse("")
            )

    async def test_an_allowed_private_host_needs_no_secret(self) -> None:
        open_fake = FakeSignalCli(secret=None)
        open_fake.add_account(ACI, NUMBER)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                daemon_module,
                "guarded_async_client",
                lambda policy, **kwargs: open_fake.client(**kwargs),
            )
            await SignalAdapter.verify_credentials(own(), outbound_policy=PRIVATE)

    async def test_a_public_host_needs_https(self, fake: FakeSignalCli) -> None:
        with pytest.raises(BridgeCredentialError, match="over https"):
            await SignalAdapter.verify_credentials(
                own_with(fake, daemon_url=f"http://{PUBLIC_ADDRESS}:8080"),
                outbound_policy=PRIVATE,
            )

    async def test_a_public_host_needs_a_secret(self, fake: FakeSignalCli) -> None:
        with pytest.raises(BridgeCredentialError, match="needs a secret"):
            await SignalAdapter.verify_credentials(
                own(daemon_url=f"https://{PUBLIC_ADDRESS}"), outbound_policy=PRIVATE
            )

    async def test_the_servers_daemon_is_refused_whatever_the_policy(
        self, fake: FakeSignalCli
    ) -> None:
        server = daemon_module.SignalDaemon.for_server(
            "http://127.0.0.2:8080", "a-server-token-that-is-long-enough"
        )
        try:
            for url in ("http://127.0.0.2:8080", "http://127.0.0.2:8080/"):
                with pytest.raises(BridgeCredentialError, match="server's own"):
                    await SignalAdapter.verify_credentials(
                        own_with(fake, daemon_url=url), outbound_policy=PRIVATE
                    )
        finally:
            await server.aclose()
            daemon_module._server_daemons.clear()

    async def test_the_servers_daemon_under_another_name_is_refused(
        self, fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The server's daemon registered by a name, reached by an address
        that name resolves to: a different origin, the same daemon."""

        async def resolve(host: str, port: int) -> list[str]:
            assert host == "server-signal.test"
            return ["127.0.0.7"]

        monkeypatch.setattr(daemon_module, "_resolve_any", resolve)
        server = daemon_module.SignalDaemon.for_server(
            "http://server-signal.test:8080", "a-server-token-that-is-long-enough"
        )
        try:
            with pytest.raises(BridgeCredentialError, match="server's own"):
                await SignalAdapter.verify_credentials(
                    own_with(fake, daemon_url="http://127.0.0.7:8080"),
                    outbound_policy=PRIVATE,
                )
            assert fake.calls == [], "the server's daemon is never asked"
            await SignalAdapter.verify_credentials(
                own_with(fake, daemon_url="http://127.0.0.7:8081"),
                outbound_policy=PRIVATE,
            )
        finally:
            await server.aclose()
            daemon_module._server_daemons.clear()

    async def test_a_server_daemon_name_that_does_not_resolve_is_said_so(
        self,
        fake: FakeSignalCli,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Its name is still refused by origin; an address it can't be
        compared with is let through, with a warning."""

        async def unresolvable(host: str, port: int) -> list[str]:
            raise OSError("Name or service not known")

        monkeypatch.setattr(daemon_module, "_resolve_any", unresolvable)
        server = daemon_module.SignalDaemon.for_server(
            "http://server-signal.test:8080", "a-server-token-that-is-long-enough"
        )
        try:
            await SignalAdapter.verify_credentials(
                own_with(fake, daemon_url="http://127.0.0.7:8080"),
                outbound_policy=PRIVATE,
            )
            assert "Could not resolve the server's Signal daemon" in caplog.text
            with pytest.raises(BridgeCredentialError, match="server's own"):
                await SignalAdapter.verify_credentials(
                    own_with(fake, daemon_url="http://server-signal.test:8080"),
                    outbound_policy=OutboundPolicy.parse("server-signal.test"),
                )
        finally:
            await server.aclose()
            daemon_module._server_daemons.clear()

    async def test_shared_is_not_checked_here(self, fake: FakeSignalCli) -> None:
        await SignalAdapter.verify_credentials(shared(), outbound_policy=PRIVATE)
        assert fake.calls == []
