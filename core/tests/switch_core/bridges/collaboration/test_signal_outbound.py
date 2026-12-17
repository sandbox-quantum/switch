"""What Switch sends to a signal-cli daemon and how it reads the answers:
answers and event streams read only up to a size and never inflated, event
streams on a client of their own, the time a call is given, data addresses
signal-cli can read, and what each kind of failure becomes for the core."""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import re
import string
from collections.abc import AsyncIterator, Callable, Iterable

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    RichContentFailed,
)
from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    DirectMessageUnavailable,
    DirectPrompt,
    OutboundAttachment,
    PendingFile,
)
from switch_core.bridges.collaboration.signal import config as config_module
from switch_core.bridges.collaboration.signal import daemon as daemon_module
from switch_core.bridges.collaboration.signal.adapter import SignalAdapter
from switch_core.bridges.collaboration.signal.daemon import (
    SignalAnswerLost,
    SignalAnswerTooLarge,
    SignalAnswerUnreadable,
    SignalDaemon,
    SignalDaemonError,
)
from switch_core.bridges.collaboration.signal.sends import SignalThrottled
from switch_core.outbound import OutboundPolicy

from .signal_fakes import DAEMON_URL, FakeSignalCli, served_over_http
from .test_signal_adapter import (
    ACCOUNT,
    ALICE,
    GROUP,
    GROUP_CHANNEL,
    STRANGER,
    Open,
    card,
    fake,
    running,
    until,
)

__all__ = ["fake", "running"]


class _Body(httpx.AsyncByteStream):
    """A response body handed over chunk by chunk, as off the network, and
    never read ahead by httpx."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _contact(aci: str, *, phone_name: str | None) -> dict[str, object]:
    """A contact as signal-cli 0.14.11 lists it (`JsonContact`), with the
    profile Signal gave for them."""
    return {
        "number": None,
        "uuid": aci,
        "username": None,
        "name": phone_name,
        "givenName": phone_name,
        "familyName": None,
        "nickName": None,
        "nickGivenName": None,
        "nickFamilyName": None,
        "note": None,
        "color": "ULTRAMARINE",
        "isArchived": False,
        "isBlocked": False,
        "isHidden": False,
        "messageExpirationTime": 0,
        "profileSharing": True,
        "unregistered": False,
        "profile": {
            "lastUpdateTimestamp": 1765900000000,
            "givenName": "Sam",
            "familyName": "Example",
            "about": "Here for the community chat",
            "aboutEmoji": None,
            "hasAvatar": True,
            "mobileCoinAddress": None,
            "badges": [],
        },
    }


def _daemon(handler: Callable[[httpx.Request], httpx.Response]) -> SignalDaemon:
    transport = httpx.MockTransport(handler)
    return SignalDaemon(
        http=httpx.AsyncClient(transport=transport),
        streams=httpx.AsyncClient(transport=transport),
        url=DAEMON_URL,
        secret=None,
    )


class TestAnswers:
    async def test_each_answer_is_read_only_as_far_as_its_call_can_answer(
        self,
    ) -> None:
        """An answer is parsed whole once read, at many times its size, so a
        daemon answering a small call with megabytes costs only what that
        call can answer: a few KiB for its version, more for a send's
        results or a list, and a file's size for a file."""
        handed: list[str] = []

        def chunks(method: str) -> Iterable[bytes]:
            for _ in range(272):
                handed.append(method)
                yield b"x" * 65536

        def handler(request: httpx.Request) -> httpx.Response:
            method = json.loads(request.content)["method"]
            return httpx.Response(200, stream=_Body(chunks(method)))

        daemon = _daemon(handler)
        session = daemon.for_account(ACCOUNT)
        with pytest.raises(SignalAnswerTooLarge, match="over 65536 bytes"):
            await daemon.version()
        with pytest.raises(SignalAnswerTooLarge, match="over 1048576 bytes"):
            await session.call("send", {"recipient": [ALICE], "message": "hi"})
        with pytest.raises(SignalAnswerTooLarge, match="over 2097152 bytes"):
            await daemon.account_listing()
        with pytest.raises(SignalAnswerTooLarge, match="over 16777216 bytes"):
            await session.call("listGroups", {})
        with pytest.raises(SignalAnswerTooLarge, match="over 16777216 bytes"):
            await session.call("listContacts", {})
        with pytest.raises(SignalAnswerTooLarge, match="over 1024 bytes"):
            await session.call(
                "getAttachment", {"id": "Ab12Cd34Ef56"}, answer_limit=1024
            )
        assert {m: handed.count(m) for m in dict.fromkeys(handed)} == {
            "version": 2,
            "send": 17,
            "listAccounts": 33,
            "listGroups": 257,
            "listContacts": 257,
            "getAttachment": 1,
        }

    async def test_an_account_with_thousands_of_contacts_has_them_read(
        self, running: Open, fake: FakeSignalCli
    ) -> None:
        """signal-cli lists each contact whole, with its profile, and lists
        everyone the account ever wrote to: a community account's contacts
        run to megabytes, and are still read, so the phone's own contacts
        are spared the hello and everyone else gets it."""
        written_to = [
            _contact(f"{i:08x}-5555-4555-8555-{i:012x}", phone_name=None)
            for i in range(6000)
        ]
        contacts = [*written_to, _contact(ALICE, phone_name="Ally")]
        assert len(json.dumps(contacts)) > 2 * 1024 * 1024
        fake.accounts[ACCOUNT].contacts = contacts
        b = await running()
        assert not await b.adapter.may_greet(ALICE)
        assert await b.adapter.may_greet(written_to[0]["uuid"])
        assert await b.adapter.may_greet(STRANGER)

    async def test_a_file_is_read_only_to_the_size_its_caller_gives(self) -> None:
        daemon = _daemon(lambda request: httpx.Response(200, json={"result": {}}))
        with pytest.raises(ValueError, match="getAttachment"):
            await daemon.for_account(ACCOUNT).call(
                "getAttachment", {"id": "Ab12Cd34Ef56"}
            )

    async def test_a_compressed_answer_is_refused_never_inflated(self) -> None:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"version": "0" * 50_000_000}}
        ).encode()
        bomb = gzip.compress(body, compresslevel=9)
        assert len(bomb) < 200_000
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200, headers={"content-encoding": "gzip"}, stream=_Body([bomb])
            )

        with pytest.raises(SignalDaemonError, match="compressed"):
            await _daemon(handler).version()
        assert seen[0].headers["accept-encoding"] == "identity"

    async def test_a_compressed_event_stream_is_refused(self) -> None:
        daemon = _daemon(
            lambda request: httpx.Response(
                200,
                headers={
                    "content-encoding": "gzip",
                    "content-type": "text/event-stream",
                },
                stream=_Body([gzip.compress(b'data:{"account": "x"}\n\n')]),
            )
        )
        with pytest.raises(SignalDaemonError, match="compressed"):
            async for _ in daemon.events(ACCOUNT, None):
                pass

    async def test_an_event_stream_line_over_the_limit_is_never_held(self) -> None:
        long_event = (
            b'id:1\ndata:{"account": "x", "envelope": {"pad": "'
            + b"y" * 500
            + b'"}}\n\n'
        )
        chunks = [long_event[i : i + 64] for i in range(0, len(long_event), 64)]
        chunks.append(b'id:2\ndata:{"account": "x"}\n\n')

        async def feed() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        lines = [line async for line in daemon_module._sse_lines(feed(), 100)]
        assert lines == ["id:1", None, "", "id:2", 'data:{"account": "x"}', ""]

    async def test_an_event_over_the_limit_is_skipped(self) -> None:
        pad = "y" * 60

        async def feed() -> AsyncIterator[str | None]:
            for line in [
                "id:1",
                'data:{"account": "x", "envelope":',
                f'data: {{"a": "{pad}",',
                f'data: "b": "{pad}"}}}}',
                "",
                "id:2",
                'data:{"account": "x"}',
                "",
            ]:
                yield line

        events = [e async for e in daemon_module._read_events(feed(), 100)]
        assert [e.id for e in events] == ["2"]


class TestTimeouts:
    async def test_connecting_is_given_ten_seconds_and_streams_too(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/api/v1/events":
                return httpx.Response(200, stream=_Body([b""]))
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"version": "0.14.11"}}
            )

        daemon = _daemon(handler)
        await daemon.version()
        async for _ in daemon.events(ACCOUNT, None):
            pass
        rpc, stream = (request.extensions["timeout"] for request in seen)
        assert rpc["connect"] == daemon_module.CONNECT_TIMEOUT == 10.0
        assert rpc["read"] == 30.0
        assert stream["connect"] == 10.0
        assert stream["read"] == daemon_module.STREAM_READ_TIMEOUT

    async def test_a_send_carrying_files_waits_for_their_upload(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"timestamp": 1, "results": []},
                },
            )

        session = _daemon(handler).for_account(ACCOUNT)
        data = "data:image/png;base64," + base64.b64encode(b"\0" * 4_000_000).decode()
        await session.call("send", {"recipient": [ALICE], "message": "hi"})
        await session.call("send", {"recipient": [ALICE], "attachment": [data]})
        text, files = (request.extensions["timeout"] for request in seen)
        assert text["read"] == 30.0
        assert files["read"] >= 30.0 + len(data) / (128 * 1024)
        assert files["connect"] == 10.0


class TestStreams:
    async def test_more_streams_than_a_pool_holds_leave_sends_free(self) -> None:
        fake = FakeSignalCli()
        fake.add_account(ACCOUNT, None)
        streams = 110
        async with served_over_http(fake) as url:
            daemon = SignalDaemon.for_server(url, str(fake.secret))
            readers: list[asyncio.Task[None]] = []

            async def read() -> None:
                async for _ in daemon.events(ACCOUNT, None):
                    pass

            try:
                for _ in range(streams):
                    readers.append(asyncio.create_task(read()))
                await until(lambda: len(fake.stream_requests) == streams, 10)
                assert await asyncio.wait_for(daemon.version(), 5) == "0.14.11"
                await asyncio.wait_for(
                    daemon.for_account(ACCOUNT).call(
                        "send", {"recipient": [ALICE], "message": "hi"}
                    ),
                    5,
                )
            finally:
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
                await daemon.aclose()
                daemon_module._server_daemons.clear()


# signal-cli's `DataURI.of` (v0.14.11), as Python: its two patterns, and
# `URLDecoder.decode`, which refuses a `%` not followed by two hex digits.
_DATA_URI = re.compile(
    r"\Adata:(?P<type>.+?/.+?)?(?P<parameters>;.+?=.+?)?(?P<base64>;base64)?,(?P<data>.+)\Z",
    re.IGNORECASE,
)
_PARAMETER = re.compile(r";(?P<key>.+)=(?P<value>.+)", re.IGNORECASE)


def _url_decode(value: str) -> str:
    out = bytearray()
    index = 0
    while index < len(value):
        char = value[index]
        if char == "+":
            out += b" "
            index += 1
        elif char == "%":
            digits = value[index + 1 : index + 3]
            if len(digits) < 2 or any(d not in string.hexdigits for d in digits):
                raise ValueError("Illegal hex characters in escape (%) pattern")
            out.append(int(digits, 16))
            index += 3
        else:
            out += char.encode()
            index += 1
    return out.decode()


def _as_signal_cli_reads(uri: str) -> tuple[dict[str, str], bytes]:
    match = _DATA_URI.match(uri)
    assert match is not None, uri
    parameters: dict[str, str] = {}
    position = 0
    params = match.group("parameters") or ""
    while (found := _PARAMETER.match(params, position)) is not None:
        parameters[found.group("key")] = _url_decode(found.group("value"))
        if found.end() == position:
            break
        position = found.end()
    return parameters, base64.b64decode(match.group("data"))


class TestSends:
    async def test_filenames_reach_signal_cli_as_they_were_named(
        self, running: Open
    ) -> None:
        b = await running()
        names = ["Q3 growth 12%.png", "a+b.png", "x=y.png", "100%ab.png", "résumé.pdf"]
        await b.adapter.send_attachments(
            ALICE,
            "helper",
            [
                OutboundAttachment(filename=name, mimetype="image/png", data=b"png")
                for name in names
            ],
            caption=None,
        )
        (params,) = b.fake.sent()
        read = [_as_signal_cli_reads(uri) for uri in params["attachment"]]
        assert [parameters["filename"] for parameters, _ in read] == names
        assert all(data == b"png" for _, data in read)

    @pytest.mark.parametrize("status", [502, 503])
    async def test_a_daemon_down_behind_its_proxy_is_waited_out(
        self, running: Open, status: int
    ) -> None:
        b = await running()
        _answer_rpc_with(b.fake, status)
        with pytest.raises(SignalThrottled):
            await b.adapter.send_message(ALICE, "helper", "hi")

    async def test_a_proxy_that_gave_up_waiting_may_have_sent(
        self, running: Open
    ) -> None:
        b = await running()
        _answer_rpc_with(b.fake, 504)
        with pytest.raises(SignalAnswerLost) as lost:
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert SignalAdapter.classify_refusal(lost.value) == "permanent"

    @pytest.mark.parametrize(
        "answer", ["compressed", "too_large", "not_json", "no_timestamp"]
    )
    async def test_a_send_whose_answer_cant_be_read_is_not_sent_again(
        self, running: Open, answer: str
    ) -> None:
        """signal-cli answered, so the message went out: sending it again
        would show it twice. "permanent" is what keeps the core from
        trying it again."""
        b = await running()
        _answer_sends_unreadably(b.fake, answer)
        with pytest.raises(SignalAnswerUnreadable) as unreadable:
            await b.adapter.send_message(ALICE, "helper", "hi")
        assert SignalAdapter.classify_refusal(unreadable.value) == "permanent"
        assert len(b.fake.sent()) == 1

    async def test_a_file_over_the_cap_is_never_read_whole(self, running: Open) -> None:
        b = await running()
        b.adapter.set_max_attachment_bytes(1024)
        b.fake.accounts[ACCOUNT].attachments["Ab12Cd34Ef56.png"] = b"\0" * 10_000
        with pytest.raises(FileTooLarge, match="more than 1024 bytes"):
            await b.adapter.download_inbound_file(
                PendingFile(
                    filename="a.png",
                    mimetype="image/png",
                    size=None,
                    source="Ab12Cd34Ef56.png",
                )
            )


def _answer_sends_unreadably(fake: FakeSignalCli, how: str) -> None:
    """Every send carried out by signal-cli, and its answer one Switch can't
    read: compressed by a proxy, over the size a send's answer is read to,
    not JSON, or naming no timestamp."""
    handle = fake.transport.handler

    async def handler(request: httpx.Request) -> httpx.Response:
        response: httpx.Response = await handle(request)  # type: ignore[misc]
        if (
            request.url.path != "/api/v1/rpc"
            or json.loads(request.content)["method"] != "send"
        ):
            return response
        if how == "compressed":
            return httpx.Response(
                200,
                headers={"content-encoding": "gzip"},
                content=gzip.compress(response.content),
            )
        if how == "too_large":
            padded = {
                **response.json(),
                "pad": "x" * daemon_module.SEND_ANSWER_LIMIT,
            }
            return httpx.Response(200, json=padded)
        if how == "not_json":
            return httpx.Response(200, content=b"<html>Bad gateway</html>")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    fake.transport.handler = handler  # type: ignore[assignment]


def _answer_rpc_with(fake: FakeSignalCli, status: int) -> None:
    """Every call answered with `status` by the proxy, as Caddy or nginx do
    for a signal-cli that is down; event streams go on."""
    handle = fake.transport.handler

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/rpc":
            return httpx.Response(status)
        return await handle(request)  # type: ignore[no-any-return,misc]

    fake.transport.handler = handler  # type: ignore[assignment]


_RATE_LIMITED = (
    -5,
    "Failed to send message due to rate limiting",
    {
        "response": {
            "timestamp": 1,
            "results": [
                {
                    "recipientAddress": {"uuid": ALICE},
                    "type": "RATE_LIMIT_FAILURE",
                    "retryAfterSeconds": 10,
                }
            ],
        }
    },
)


class TestWorking:
    async def test_a_passing_failure_to_take_the_mark_off_is_tried_again(
        self, running: Open
    ) -> None:
        b = await running()
        ref = f"100:{ALICE}"
        await b.adapter.mark_activity(
            ALICE, ref, agent_name="helper", mark="working", on=True
        )
        b.fake.answer("sendReaction", error=_RATE_LIMITED)
        with pytest.raises(SignalThrottled):
            await b.adapter.mark_activity(
                ALICE, ref, agent_name="helper", mark="working", on=False
            )
        await b.adapter.mark_activity(
            ALICE, ref, agent_name="helper", mark="working", on=False
        )
        assert b.fake.sent("sendReaction")[-1]["remove"] is True

    async def test_a_refused_mark_stops_the_typing_it_started(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer(
            "sendReaction",
            error=(-1, f"User is not a member in group: Team ({GROUP})", None),
        )
        with pytest.raises(ActivityMarkRefused):
            await b.adapter.mark_activity(
                GROUP_CHANNEL,
                f"100:{ALICE}",
                agent_name="helper",
                mark="working",
                on=True,
            )
        assert b.fake.sent("sendTyping")[-1]["stop"] is True
        count = len(b.fake.sent("sendTyping"))
        await asyncio.sleep(0.05)
        assert len(b.fake.sent("sendTyping")) == count

    async def test_a_turn_with_no_message_to_mark_types_once(
        self, running: Open
    ) -> None:
        b = await running()
        await b.adapter.notify_working(ALICE, "helper", None)
        await asyncio.sleep(0.05)
        assert [p["stop"] for p in b.fake.sent("sendTyping")] == [False]


class TestCards:
    async def test_a_card_that_surely_went_nowhere_is_failed(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer(
            "send",
            error=(
                -32603,
                "Failed to send message: boom (IOException) (UnexpectedErrorException)",
                None,
            ),
        )
        with pytest.raises(RichContentFailed):
            await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))
        b.fake.accounts.pop(ACCOUNT)
        b.adapter._session = None
        with pytest.raises(RichContentFailed):
            await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))

    async def test_a_card_whose_answer_was_lost_is_left_unsure(
        self, running: Open
    ) -> None:
        b = await running()
        _answer_rpc_with(b.fake, 504)
        with pytest.raises(SignalAnswerLost):
            await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))

    @pytest.mark.parametrize(
        "answer", ["compressed", "too_large", "not_json", "no_timestamp"]
    )
    async def test_a_card_whose_answer_cant_be_read_is_left_unsure(
        self, running: Open, answer: str
    ) -> None:
        """Not `RichContentFailed`, which posts the card again: signal-cli
        sent it before Switch found it couldn't read the answer."""
        b = await running()
        _answer_sends_unreadably(b.fake, answer)
        with pytest.raises(SignalAnswerUnreadable) as unreadable:
            await b.adapter.post_rich(ALICE, "helper", card("Allow", "Deny"))
        assert SignalAdapter.classify_refusal(unreadable.value) == "permanent"
        assert len(b.fake.sent()) == 1


class TestDirectPrompts:
    async def test_a_prompt_whose_poll_failed_says_the_message_arrived(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer("sendPollCreate", error=_RATE_LIMITED)
        with pytest.raises(DirectMessageUnavailable) as raised:
            await b.adapter.send_direct_prompt(
                STRANGER,
                DirectPrompt(text="Is this you?", token="t", labels=("1", "2")),
            )
        reason = str(raised.value)
        assert "reached that Signal account" in reason
        assert "couldn't message" not in reason
        assert "again" not in reason

    async def test_a_prompt_that_went_nowhere_promises_nothing(
        self, running: Open
    ) -> None:
        b = await running()
        b.fake.answer("send", error=_RATE_LIMITED)
        with pytest.raises(DirectMessageUnavailable) as raised:
            await b.adapter.send_direct_prompt(
                STRANGER,
                DirectPrompt(text="Is this you?", token="t", labels=("1", "2")),
            )
        reason = str(raised.value)
        assert reason.startswith("Switch couldn't message that Signal account")
        assert "again" not in reason
        assert "Use the code instead." in reason


class TestCheck:
    async def test_a_huge_answer_to_the_check_is_refused_having_read_little(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Anyone setting up a connection can point the check at any daemon,
        and an answer is parsed whole once read: its version and its
        accounts are each read only a little way."""
        handed: list[str] = []

        def chunks(method: str) -> Iterable[bytes]:
            for _ in range(256):
                handed.append(method)
                yield b"{}," * 21845 + b"{"

        def answer(request: httpx.Request) -> httpx.Response:
            method = json.loads(request.content)["method"]
            if method == "version" and huge == "accounts":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": 1, "result": {"version": "0.14.11"}},
                )
            return httpx.Response(200, stream=_Body(chunks(method)))

        def client(policy: OutboundPolicy, **kwargs: object) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.MockTransport(answer),
                **kwargs,  # type: ignore[arg-type]
            )

        monkeypatch.setattr(daemon_module, "guarded_async_client", client)
        for huge, method in (("version", "version"), ("accounts", "listAccounts")):
            handed.clear()
            with pytest.raises(BridgeCredentialError, match="over 65536 bytes"):
                await config_module.check_own_daemon(
                    "http://127.0.0.1:8080", None, OutboundPolicy.parse("127.0.0.0/8")
                )
            assert handed == [method, method]

    async def test_a_daemon_that_never_answers_is_said_so_in_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        accepted: list[asyncio.StreamWriter] = []

        async def hold(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            accepted.append(writer)

        server = await asyncio.start_server(hold, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(config_module, "CHECK_DEADLINE_SECONDS", 0.3)
        try:
            with pytest.raises(BridgeCredentialError, match="didn't answer within"):
                await asyncio.wait_for(
                    config_module.check_own_daemon(
                        f"http://127.0.0.1:{port}",
                        None,
                        OutboundPolicy.parse("127.0.0.0/8"),
                    ),
                    5,
                )
        finally:
            for writer in accepted:
                writer.close()
            server.close()
            await server.wait_closed()
