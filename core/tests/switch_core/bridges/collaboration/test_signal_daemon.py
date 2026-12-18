"""The signal-cli daemon client: what it sends, what it refuses to send, and
how it reads the event stream."""

from __future__ import annotations

import asyncio
import json
import traceback

import httpx
import pytest

from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal.daemon import (
    MESSAGING_METHODS,
    SignalDaemon,
    SignalDaemonError,
    SignalDaemonUnauthorized,
    SignalHostRefused,
    SignalStreamSilent,
    daemon_origin,
    is_server_daemon,
    normalize_aci,
)
from switch_core.outbound import OutboundPolicy, OutboundURLRefused

from .signal_fakes import DAEMON_SECRET, DAEMON_URL, FakeSignalCli, served_over_http

ACI = "0b6c1a52-1d3c-4f0e-9a51-6f1b2a3c4d5e"
OTHER = "9f8e7d6c-5b4a-4321-8fed-cba987654321"
NUMBER = "+15550100001"


@pytest.fixture
def fake() -> FakeSignalCli:
    fake = FakeSignalCli()
    fake.add_account(ACI, NUMBER)
    fake.add_account(OTHER, None)
    return fake


async def test_account_is_applied_last_so_params_cannot_name_another(
    fake: FakeSignalCli,
) -> None:
    session = fake.daemon().for_account(ACI)
    await session.call(
        "send", {"recipient": [OTHER], "message": "hi", "account": OTHER}
    )
    _, params = fake.calls[-1]
    assert params["account"] == ACI


async def test_a_call_for_no_account_may_not_carry_one(fake: FakeSignalCli) -> None:
    with pytest.raises(ValueError, match="account="):
        await fake.daemon().call(
            "listGroups",
            {"account": ACI},
            account=None,
            timeout=5,
            answer_limit=daemon_module.LIST_ANSWER_LIMIT,
        )
    assert fake.calls == []


@pytest.mark.parametrize(
    "method",
    [
        "register",
        "verify",
        "startLink",
        "finishLink",
        "deleteLocalAccountData",
        "updateAccount",
        "updateProfile",
        "removeContact",
        "submitRateLimitChallenge",
    ],
)
async def test_an_account_session_refuses_anything_but_messaging(
    fake: FakeSignalCli, method: str
) -> None:
    assert method not in MESSAGING_METHODS
    with pytest.raises(PermissionError):
        await fake.daemon().for_account(ACI).call(method, {})
    assert fake.calls == []


async def test_update_group_only_accepts_an_invite(fake: FakeSignalCli) -> None:
    session = fake.daemon().for_account(ACI)
    with pytest.raises(PermissionError, match="accept an invite"):
        await session.call("updateGroup", {"groupId": "g1", "member": [OTHER]})
    fake.group(ACI, "g1", members=[OTHER], pending=[ACI], member=False)
    await session.call("updateGroup", {"groupId": "g1"})
    assert fake.accounts[ACI].groups["g1"]["isMember"] is True


async def test_the_proxy_refusing_the_secret_is_unauthorized() -> None:
    fake = FakeSignalCli()
    fake.add_account(ACI, NUMBER)
    wrong = SignalDaemon(
        http=fake.client(), streams=fake.client(), url=DAEMON_URL, secret="wrong"
    )
    with pytest.raises(SignalDaemonUnauthorized):
        await wrong.version()


async def test_signal_clis_host_rule_is_its_own_error() -> None:
    fake = FakeSignalCli(host_rule=True)
    with pytest.raises(SignalHostRefused):
        await fake.daemon().version()


async def test_json_rpc_errors_carry_code_message_and_data(fake: FakeSignalCli) -> None:
    fake.answer(
        "send",
        error=(
            -5,
            "Failed to send message due to rate limiting",
            {"response": {"timestamp": 1, "results": []}},
        ),
    )
    with pytest.raises(SignalDaemonError) as raised:
        await fake.daemon().for_account(ACI).call("send", {"recipient": [OTHER]})
    assert raised.value.code == -5
    assert raised.value.data == {"response": {"timestamp": 1, "results": []}}


async def test_an_error_naming_a_number_carries_none(fake: FakeSignalCli) -> None:
    """signal-cli names a recipient by number in some errors
    (`UntrustedIdentityException`). Nothing of the error carries it, so no
    log line or traceback that shows the error does."""
    fake.answer(
        "send",
        error=(-32603, f"Failed to send message: Untrusted identity: {NUMBER}", None),
    )
    with pytest.raises(SignalDaemonError) as raised:
        await fake.daemon().for_account(ACI).call("send", {"recipient": [OTHER]})
    shown = "".join(traceback.format_exception(raised.value))
    for text in (raised.value.message, repr(raised.value), shown):
        assert NUMBER.lstrip("+") not in text
    assert (
        raised.value.message == "Failed to send message: Untrusted identity: [number]"
    )


async def test_an_unknown_account_is_invalid_params(fake: FakeSignalCli) -> None:
    session = fake.daemon().for_account("11111111-2222-4333-8444-555555555555")
    with pytest.raises(SignalDaemonError) as raised:
        await session.call("listGroups", {})
    assert raised.value.code == -32602


async def test_accounts_are_listed_with_and_without_numbers(
    fake: FakeSignalCli,
) -> None:
    accounts = await fake.daemon().list_accounts()
    assert {(a.aci, a.number) for a in accounts} == {(ACI, NUMBER), (OTHER, None)}


async def test_delete_local_account_data_ignores_registration(
    fake: FakeSignalCli,
) -> None:
    assert await fake.daemon().delete_local_account_data(ACI) == "deleted"
    assert fake.calls[-1] == (
        "deleteLocalAccountData",
        {"ignoreRegistered": True, "account": ACI},
    )
    assert ACI not in fake.accounts


async def test_deleting_an_account_the_daemon_lacks_succeeds(
    fake: FakeSignalCli,
) -> None:
    """signal-cli makes an empty account to delete, so asking again after
    the account went is no error."""
    gone = "11111111-2222-4333-8444-555555555555"
    assert await fake.daemon().delete_local_account_data(gone) == "deleted"
    assert fake.answered("deleteLocalAccountData") == [
        ({"ignoreRegistered": True, "account": gone}, {})
    ]


@pytest.mark.parametrize("still_listed", [True, False])
async def test_no_such_account_is_believed_only_once_the_list_agrees(
    fake: FakeSignalCli, still_listed: bool
) -> None:
    """Not listed, the daemon doesn't hold the account loaded, and says
    nothing was deleted: signal-cli 0.14.11 answers -32602 when it could not
    load the account's files, which are then still on its volume."""
    account = ACI if still_listed else "11111111-2222-4333-8444-555555555555"
    fake.answer(
        "deleteLocalAccountData",
        error=(-32602, "Failed to load the given account", None),
    )
    if still_listed:
        with pytest.raises(SignalDaemonError) as raised:
            await fake.daemon().delete_local_account_data(account)
        assert raised.value.code == -32602
    else:
        assert await fake.daemon().delete_local_account_data(account) == "not_held"
    assert [name for name, _ in fake.calls] == [
        "deleteLocalAccountData",
        "listAccounts",
    ]


async def test_linking_an_account_the_daemon_has_is_refused(
    fake: FakeSignalCli,
) -> None:
    fake.next_link = (ACI, NUMBER)
    with pytest.raises(SignalDaemonError) as refused:
        await fake.daemon().finish_link("sgnl://linkdevice?x", "Switch")
    assert refused.value.code == -1
    assert refused.value.message.startswith("The user [number] already exists\n")


async def test_attachments_are_the_daemons_whichever_account_asks(
    fake: FakeSignalCli,
) -> None:
    """signal-cli keeps one attachments folder for every account."""
    fake.accounts[ACI].attachments["Ab12Cd34Ef56.png"] = b"\x89PNG"
    other = fake.daemon().for_account(OTHER)
    result = await other.call(
        "getAttachment", {"id": "Ab12Cd34Ef56.png"}, answer_limit=1024
    )
    assert result == {"data": "iVBORw=="}


async def test_linking_a_numberless_account(fake: FakeSignalCli) -> None:
    fresh = "22222222-3333-4444-8555-666666666666"
    fake.next_link = (fresh.replace("-", "").upper(), None)
    linked = await fake.daemon().finish_link("sgnl://linkdevice?x", "Switch")
    assert linked.aci == fresh
    assert linked.number is None


def test_acis_are_normalised_with_or_without_dashes() -> None:
    assert normalize_aci(ACI.replace("-", "").upper()) == ACI
    assert normalize_aci(f" {ACI.upper()} ") == ACI
    assert normalize_aci(NUMBER) is None
    assert normalize_aci("not-an-aci") is None


async def test_events_are_one_accounts_resumed_after_the_last_id(
    fake: FakeSignalCli,
) -> None:
    daemon = fake.daemon()
    received: list[str] = []

    async def read(last: str | None, count: int) -> list[str | None]:
        ids: list[str | None] = []
        async for event in daemon.events(OTHER, last):
            assert event.account == OTHER
            ids.append(event.id)
            received.append(str(event.envelope["dataMessage"]["message"]))  # type: ignore[index]
            if len(ids) == count:
                break
        return ids

    fake.deliver(OTHER, fake.message(ACI, "one"))
    fake.deliver(ACI, fake.message(OTHER, "for the other account"))
    first = await asyncio.wait_for(read(None, 1), 2)
    fake.deliver(OTHER, fake.message(ACI, "two"))
    fake.deliver(OTHER, fake.message(ACI, "three"))
    await asyncio.sleep(0)
    await fake.drop_streams()
    second = await asyncio.wait_for(read(first[-1], 2), 2)
    assert received == ["one", "two", "three"]
    request = fake.stream_requests[-1]
    assert request.url.params["account"] == OTHER
    assert request.headers["last-event-id"] == first[-1]
    assert second[0] != first[0]


async def test_a_stream_for_no_account_is_refused(fake: FakeSignalCli) -> None:
    with pytest.raises(ValueError):
        async for _ in fake.daemon().events("", None):
            pass
    assert fake.stream_requests == [], "never opened: it would carry every account"


async def test_signal_cli_streams_every_account_to_a_request_naming_none(
    fake: FakeSignalCli,
) -> None:
    """What `SignalDaemon.events` refuses to open, as signal-cli serves it."""
    fake.deliver(ACI, fake.message(OTHER, "for the first"))
    fake.deliver(OTHER, fake.message(ACI, "for the other"))
    async with (
        fake.client() as http,
        http.stream(
            "GET",
            f"{DAEMON_URL}/api/v1/events",
            headers={"Authorization": f"Bearer {DAEMON_SECRET}"},
        ) as response,
    ):
        assert response.status_code == 200
        accounts: list[str] = []
        async with asyncio.timeout(5):
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    accounts.append(json.loads(line[5:])["account"])
                if len(accounts) == 2:
                    break
    assert sorted(accounts) == sorted([NUMBER, OTHER])


async def test_a_stream_for_an_unknown_account_fails(fake: FakeSignalCli) -> None:
    with pytest.raises(SignalDaemonError) as raised:
        async for _ in fake.daemon().events(
            "33333333-4444-4555-8666-777777777777", None
        ):
            pass
    assert raised.value.code == 400


async def test_a_stream_answered_then_silent_is_told_from_one_never_answered(
    fake: FakeSignalCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a real connection: a stream answered and then sent nothing, not
    even keepalives, as a proxy that buffers it leaves it, is
    `SignalStreamSilent`; one whose answer never came is a plain read
    timeout."""
    monkeypatch.setattr(daemon_module, "STREAM_READ_TIMEOUT", 0.2)
    released = asyncio.Event()

    async def never_answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await released.wait()
        writer.close()

    hung = await asyncio.start_server(never_answer, "127.0.0.1", 0)
    hung_url = f"http://127.0.0.1:{hung.sockets[0].getsockname()[1]}"
    try:
        async with served_over_http(fake) as url:
            with pytest.raises(SignalStreamSilent):
                await _read_stream_of(url, fake)
        with pytest.raises(httpx.ReadTimeout) as never_answered:
            await _read_stream_of(hung_url, fake)
        assert not isinstance(never_answered.value, SignalStreamSilent)
    finally:
        released.set()
        hung.close()
        await hung.wait_closed()


async def _read_stream_of(url: str, fake: FakeSignalCli) -> None:
    daemon = SignalDaemon(
        http=httpx.AsyncClient(),
        streams=httpx.AsyncClient(),
        url=url,
        secret=fake.secret,
    )
    try:
        async for _ in daemon.events(ACI, None):
            pass
    finally:
        await daemon.aclose()


async def test_keepalives_and_junk_are_skipped() -> None:
    lines = [
        ":",
        "",
        "id:a-1",
        "event:receive",
        "data:not json",
        "",
        "id:a-2",
        "event:receive",
        'data:{"account": "x", "envelope": {"timestamp": 1}}',
        "",
    ]

    async def feed():  # type: ignore[no-untyped-def]
        for line in lines:
            yield line

    events = [e async for e in daemon_module._read_events(feed(), 1024)]
    assert [(e.id, e.account) for e in events] == [("a-2", "x")]


async def test_the_server_daemon_uses_a_plain_client_and_is_never_a_workspaces() -> (
    None
):
    url = "http://signal-daemon.internal.test:8080"
    server = SignalDaemon.for_server(url, "a-server-token-that-is-long-enough")
    try:
        for client in (server._http, server._streams):
            assert client.follow_redirects is False
            assert client.trust_env is False
        assert server._headers == {
            "Accept-Encoding": "identity",
            "Authorization": "Bearer a-server-token-that-is-long-enough",
        }
        assert is_server_daemon("HTTP://Signal-Daemon.Internal.Test:8080/")
        with pytest.raises(ValueError, match="server's own"):
            SignalDaemon.for_workspace(
                url, None, OutboundPolicy.parse("signal-daemon.internal.test")
            )
    finally:
        await server.aclose()
        daemon_module._server_daemons.clear()


def test_origins_compare_by_scheme_host_and_port() -> None:
    assert (
        daemon_origin("https://Signal.Example.com") == "https://signal.example.com:443"
    )
    assert daemon_origin("http://[::1]:8080") == "http://[::1]:8080"
    with pytest.raises(ValueError):
        daemon_origin("ftp://example.com")


async def test_a_workspace_daemon_goes_through_the_guarded_client() -> None:
    daemon = SignalDaemon.for_workspace(
        "http://localhost:8080", None, OutboundPolicy.parse("")
    )
    try:
        with pytest.raises(OutboundURLRefused):
            await daemon.version()
    finally:
        await daemon.aclose()
