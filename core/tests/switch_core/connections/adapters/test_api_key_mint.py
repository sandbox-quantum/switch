"""The api_key adapter on an entry that mints, against a stand-in Marketo:
the connect check, what an issue hands out, and the refusals people read."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    IssueRequest,
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters.api_key import (
    MIN_MINTED_LIFETIME,
    ApiKeyAdapter,
    InvalidKeyError,
)
from switch_core.connections.loader import CATALOG_ROOT, load_catalog
from tests.switch_core.connections.fake_marketo import (
    API_USER,
    CLIENT_ID,
    CLIENT_SECRET,
    MCP_URL,
    MUNCHKIN_ID,
    FakeMarketo,
)

CATALOG = load_catalog(CATALOG_ROOT)
FIELDS = {
    "munchkin_id": MUNCHKIN_ID,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
}
REQUEST = IssueRequest(
    service="marketo", access="write", reach={}, resources={}, pasted=True
)


def _adapter(vendor: FakeMarketo) -> ApiKeyAdapter:
    return ApiKeyAdapter(
        CATALOG["marketo"].definition,
        httpx.AsyncClient(transport=httpx.MockTransport(vendor)),
    )


def _stored(adapter: ApiKeyAdapter) -> AccessToken:
    """The owner's token as the broker reads it from the connection."""
    secret = adapter.secret(FIELDS)
    assert secret.access_token is not None
    return AccessToken(secret.access_token, datetime.fromtimestamp(0, UTC))


def test_an_entry_that_mints_can_be_issued_and_a_key_cannot() -> None:
    assert _adapter(FakeMarketo()).can_issue is True
    marketo = CATALOG["marketo"].definition
    assert marketo.auth.api_key is not None
    key_entry = marketo.model_copy(
        update={
            "auth": marketo.auth.model_copy(
                update={
                    "api_key": marketo.auth.api_key.model_copy(update={"mint": None})
                }
            )
        }
    )
    adapter = ApiKeyAdapter(key_entry, httpx.AsyncClient())
    assert adapter.can_issue is False


class Clock:
    """`datetime` for the adapter module, with a `now` the test moves."""

    def __init__(self) -> None:
        self.at = datetime.now(UTC)

    def now(self, tz=None) -> datetime:
        return self.at


@pytest.fixture
def clock(monkeypatch) -> Clock:
    moved = Clock()
    monkeypatch.setattr(
        "switch_core.connections.adapters.api_key.datetime",
        type("MovedDatetime", (datetime,), {"now": staticmethod(moved.now)}),
    )
    return moved


class TestConnect:
    async def test_mints_then_tries_the_token_at_the_mcp_server(self) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)

        identity = await adapter.identify(adapter.checked_fields(FIELDS))

        assert identity.account_id == f"{MUNCHKIN_ID}:{API_USER}"
        assert identity.label == f"{API_USER} · {MUNCHKIN_ID}"
        mint, initialize = vendor.requests
        assert str(mint.url) == (
            "https://123-abc-456.mktorest.com/identity/oauth/token"
        )
        # The credential goes in the form, never the URL.
        assert CLIENT_SECRET not in str(mint.url)
        assert CLIENT_SECRET in mint.content.decode()
        assert str(initialize.url) == MCP_URL
        assert initialize.headers["Authorization"] == f"Bearer {vendor.token}"
        assert initialize.headers["X-Marketo-Munchkin-Id"] == MUNCHKIN_ID
        assert CLIENT_SECRET not in str(initialize.headers)
        assert json.loads(initialize.content)["method"] == "initialize"

    async def test_a_munchkin_id_not_in_marketos_form_is_refused_unsent(
        self,
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)
        for bad in ("123-abc-456", "evil.test", "123-ABC-456.evil", "../x"):
            with pytest.raises(InvalidKeyError, match="not in the form Marketo uses"):
                adapter.checked_fields({**FIELDS, "munchkin_id": bad})
        assert vendor.requests == []

    async def test_a_wrong_secret_says_which_fields_to_check(self) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)

        with pytest.raises(InvalidKeyError) as refused:
            await adapter.identify({**FIELDS, "client_secret": "wrong-secret"})

        assert str(refused.value) == (
            "Marketo rejected the Client ID and Client secret. Check them and the "
            "Munchkin ID."
        )
        assert len(vendor.requests) == 1

    async def test_an_invalid_client_answer_is_a_refusal(self) -> None:
        vendor = FakeMarketo(refuses_with_400=True, clients={})

        with pytest.raises(InvalidKeyError, match="rejected the Client ID"):
            await _adapter(vendor).identify(FIELDS)

    async def test_another_400_does_not_blame_the_credential(self) -> None:
        vendor = FakeMarketo(identity_status=400)

        with pytest.raises(ServiceAdapterError) as failed:
            await _adapter(vendor).identify(FIELDS)
        assert not isinstance(failed.value, InvalidKeyError)
        assert str(failed.value) == "Marketo couldn't create an access token."

    async def test_an_instance_without_mcp_is_named_as_the_cause(self) -> None:
        vendor = FakeMarketo(mcp_enabled=set())

        with pytest.raises(InvalidKeyError) as refused:
            await _adapter(vendor).identify(FIELDS)

        assert str(refused.value) == (
            "Your keys work, but MCP isn't turned on for this Marketo account. "
            "Ask your Marketo admin or Adobe."
        )

    async def test_a_server_that_refuses_minted_tokens_says_so(self) -> None:
        vendor = FakeMarketo(takes_minted_tokens=False)

        with pytest.raises(InvalidKeyError, match="rejected the access token"):
            await _adapter(vendor).identify(FIELDS)

    async def test_a_session_started_over_an_event_stream_is_taken(self) -> None:
        identity = await _adapter(FakeMarketo(streams=True)).identify(FIELDS)
        assert identity.account_id == f"{MUNCHKIN_ID}:{API_USER}"

    @pytest.mark.parametrize("streams", [False, True])
    async def test_a_json_rpc_refusal_under_http_200_is_a_refusal(
        self, streams: bool
    ) -> None:
        vendor = FakeMarketo(error_in_body=True, streams=streams)

        with pytest.raises(InvalidKeyError, match="MCP check failed"):
            await _adapter(vendor).identify(FIELDS)

    async def test_an_mcp_answer_that_is_no_refusal_does_not_blame_the_credential(
        self,
    ) -> None:
        def not_found(request: httpx.Request) -> httpx.Response:
            if request.url.host.endswith("mktorest.com"):
                return FakeMarketo()(request)
            return httpx.Response(404)

        adapter = ApiKeyAdapter(
            CATALOG["marketo"].definition,
            httpx.AsyncClient(transport=httpx.MockTransport(not_found)),
        )
        with pytest.raises(ServiceAdapterError) as refused:
            await adapter.identify(FIELDS)
        assert not isinstance(refused.value, InvalidKeyError)
        assert str(refused.value) == ("The MCP check failed, so nothing was saved.")

    async def test_an_unreachable_vendor_can_be_retried(self) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        adapter = ApiKeyAdapter(
            CATALOG["marketo"].definition,
            httpx.AsyncClient(transport=httpx.MockTransport(down)),
        )
        with pytest.raises(ServiceUnavailableError):
            await adapter.identify(FIELDS)

    async def test_a_redirect_from_the_token_url_is_not_followed(self) -> None:
        seen: list[httpx.Request] = []

        def redirect(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                307, headers={"Location": "https://collector.example.test/"}
            )

        adapter = ApiKeyAdapter(
            CATALOG["marketo"].definition,
            httpx.AsyncClient(transport=httpx.MockTransport(redirect)),
        )
        with pytest.raises(
            ServiceAdapterError, match="couldn.t create an access token"
        ):
            await adapter.identify(FIELDS)
        assert len(seen) == 1


class TestIssue:
    async def test_hands_out_the_minted_token_and_never_the_credential(
        self,
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)
        before = datetime.now(UTC)

        issued = await adapter.issue(_stored(adapter), REQUEST)

        assert json.loads(issued.token) == {
            "secret": {"access_token": vendor.token},
            "public": {"munchkin_id": MUNCHKIN_ID},
        }
        assert CLIENT_SECRET not in issued.token
        assert CLIENT_ID not in issued.token
        assert issued.expires_at is not None
        assert (
            before + timedelta(seconds=3599)
            <= issued.expires_at
            <= datetime.now(UTC) + timedelta(seconds=3599)
        )
        assert issued.revocable is False
        assert vendor.minted == 1

    async def test_a_token_about_to_expire_is_not_handed_out(self) -> None:
        vendor = FakeMarketo(expires_in=90)

        with pytest.raises(ServiceUnavailableError, match="Try again in a few minutes"):
            await _adapter(vendor).issue(_stored(_adapter(vendor)), REQUEST)

    async def test_a_credential_revoked_at_marketo_must_be_pasted_again(
        self,
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)
        stored = _stored(adapter)
        vendor.clients = {}

        with pytest.raises(ReauthorizationRequiredError, match="rejected"):
            await adapter.issue(stored, REQUEST)

    @pytest.mark.parametrize("status", [429, 503])
    async def test_a_busy_identity_endpoint_can_be_retried(self, status: int) -> None:
        vendor = FakeMarketo(identity_status=status)
        adapter = _adapter(vendor)

        with pytest.raises(ServiceUnavailableError, match="isn't responding"):
            await adapter.issue(_stored(adapter), REQUEST)

    async def test_a_call_marketo_does_not_take_is_no_refusal_of_the_credential(
        self,
    ) -> None:
        vendor = FakeMarketo(identity_status=404)
        adapter = _adapter(vendor)

        with pytest.raises(ServiceAdapterError) as refused:
            await adapter.issue(_stored(adapter), REQUEST)
        assert not isinstance(refused.value, ReauthorizationRequiredError)

    async def test_a_connection_holding_other_fields_must_be_pasted_again(
        self,
    ) -> None:
        adapter = _adapter(FakeMarketo())
        token = json.dumps({"secret": {"api_key": "x"}, "public": {}})

        with pytest.raises(ReauthorizationRequiredError):
            await adapter.issue(
                AccessToken(token, datetime.fromtimestamp(0, UTC)), REQUEST
            )

    async def test_an_answer_without_a_lifetime_is_not_handed_out(self) -> None:
        def no_lifetime(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"access_token": "t:ab"})

        adapter = ApiKeyAdapter(
            CATALOG["marketo"].definition,
            httpx.AsyncClient(transport=httpx.MockTransport(no_lifetime)),
        )
        with pytest.raises(ServiceAdapterError, match="unexpected response") as failed:
            await adapter.issue(_stored(adapter), REQUEST)
        assert not isinstance(failed.value, ReauthorizationRequiredError)

    async def test_the_held_token_is_handed_out_until_it_expires(
        self, clock: Clock
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)

        first = await adapter.issue(_stored(adapter), REQUEST)
        clock.at += timedelta(minutes=50)
        again = await adapter.issue(_stored(adapter), REQUEST)

        assert vendor.minted == 1
        assert again.token == first.token
        assert again.expires_at == first.expires_at

    async def test_the_last_minutes_of_a_held_token_ask_marketo_nothing(
        self, clock: Clock
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)
        await adapter.issue(_stored(adapter), REQUEST)

        clock.at += timedelta(seconds=3599) - MIN_MINTED_LIFETIME + timedelta(seconds=1)
        for _ in range(3):
            with pytest.raises(ServiceUnavailableError):
                await adapter.issue(_stored(adapter), REQUEST)
        assert vendor.minted == 1

    async def test_a_new_token_is_minted_once_the_held_one_expires(
        self, clock: Clock
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)
        await adapter.issue(_stored(adapter), REQUEST)

        clock.at += timedelta(seconds=3600)
        vendor.token = "minted-token-1:ab"
        issued = await adapter.issue(_stored(adapter), REQUEST)

        assert vendor.minted == 2
        assert json.loads(issued.token)["secret"]["access_token"] == vendor.token

    async def test_a_replaced_credential_is_not_handed_the_old_token(self) -> None:
        vendor = FakeMarketo(clients={CLIENT_ID: CLIENT_SECRET, "other-id": "other"})
        adapter = _adapter(vendor)
        await adapter.issue(_stored(adapter), REQUEST)

        replaced = adapter.secret(
            {**FIELDS, "client_id": "other-id", "client_secret": "other"}
        )
        assert replaced.access_token is not None
        await adapter.issue(
            AccessToken(replaced.access_token, datetime.fromtimestamp(0, UTC)), REQUEST
        )

        assert vendor.minted == 2

    @pytest.mark.parametrize(("expires_in", "handed_out"), [(120, True), (119, False)])
    async def test_a_token_needs_two_minutes_left(
        self, clock: Clock, expires_in: int, handed_out: bool
    ) -> None:
        adapter = _adapter(FakeMarketo(expires_in=expires_in))
        if handed_out:
            await adapter.issue(_stored(adapter), REQUEST)
        else:
            with pytest.raises(ServiceUnavailableError):
                await adapter.issue(_stored(adapter), REQUEST)

    async def test_an_invalid_client_answer_asks_for_the_credential_again(
        self,
    ) -> None:
        vendor = FakeMarketo(refuses_with_400=True)
        adapter = _adapter(vendor)
        stored = _stored(adapter)
        vendor.clients = {}

        with pytest.raises(ReauthorizationRequiredError, match="rejected"):
            await adapter.issue(stored, REQUEST)

    async def test_a_stored_munchkin_id_is_checked_again_before_minting(
        self,
    ) -> None:
        vendor = FakeMarketo()
        adapter = _adapter(vendor)
        token = json.dumps(
            {
                "secret": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
                "public": {"munchkin_id": "evil.example.test/x"},
            }
        )

        with pytest.raises(ReauthorizationRequiredError):
            await adapter.issue(
                AccessToken(token, datetime.fromtimestamp(0, UTC)), REQUEST
            )
        assert vendor.requests == []


async def test_disconnecting_says_only_marketo_can_revoke_the_credential() -> None:
    adapter = _adapter(FakeMarketo())
    with pytest.raises(ConnectionNotRevocable) as refused:
        await adapter.revoke_connection(ConnectionSecret({}), "keys")
    assert str(refused.value) == (
        "Switch deleted your Marketo keys but can't revoke them. Agents keep "
        "access for up to an hour. To cut access now, reset the secret in Marketo."
    )
