"""A signal-cli HTTP daemon in multi-account mode, faked behind
`httpx.MockTransport`, as Switch sees it through the token proxy.

What it models, from signal-cli 0.14.11:

- JSON-RPC on `/api/v1/rpc`: the account parameter resolved by number or
  ACI, -32602 for one it doesn't have, -32601 for `listAccounts` on a daemon
  started for one account, per-recipient send results, and the all-failed
  errors (-4, -5, -1 with `data.response`).
- Server-Sent Events on `/api/v1/events?account=`: 400 for an account it
  doesn't have, and every account's events on a stream opened without one,
  ids of the form `<run>-<seq>`, a buffer replayed after `Last-Event-ID` for
  the stream's accounts only (everything buffered when the id is from
  another run), and on-connection receiving: what is delivered while no
  stream is open waits "on Signal's servers" until one opens.
  Keepalive comments (`--sse-keepalive-interval`) only when asked for
  (`keepalive_every`): without them an idle stream sends nothing at all.
- The token proxy: 401 without the right Bearer token, and any status for
  every request when asked to (a daemon behind it still starting). And
  signal-cli's own Host rule (421), when asked to.
- A device the phone removed (`unlink_device`): the account closed, and a
  stream already open for it left open.
- Linking: `startLink`, `finishLink` (signal-cli's own words for a code
  nobody scanned, and for an account it already has, unless that account's
  device was removed from the phone: then signal-cli links it again over
  what it had), and `deleteLocalAccountData`, which refuses a registered
  account without `ignoreRegistered` and, for an account the daemon doesn't
  have, makes an empty one and deletes it, so it succeeds.
- Attachments in one store every account shares, as signal-cli keeps one
  `attachments` folder and fetches an id whichever account asks.

`served_over_http` puts the same fake behind a real HTTP server on a loopback
port, for tests that reach it the way Switch reaches signal-cli.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import uvicorn

from switch_core.bridges.collaboration.signal.daemon import (
    SignalDaemon,
    normalize_aci,
)

DAEMON_URL = "http://signal-cli.test:8080"
DAEMON_SECRET = "test-daemon-token-not-a-real-secret"

#: Where Switch's image keeps signal-cli's accounts (`--config
#: /var/lib/signal-cli`), as signal-cli names an account's file.
DATA_PATH = "/var/lib/signal-cli/data"

#: What signal-cli 0.14.11's `finishLink` answers, word for word
#: (`FinishLinkCommand`, `ProvisioningManagerImpl.registerLinkedDevice`),
#: as JSON-RPC (code, message).
NO_SCAN = (
    -3,
    "Link request error: Failed to receive provisioning message (IOException)",
)
LINK_TIMED_OUT = (-1, "Link request timed out, please try again.")
DEVICE_LIMIT = (
    -3,
    "Link request error: Account has reached its linked device limit (IOException)",
)
LINKING_RATE_LIMITED = (
    -3,
    "Link request error: Device linking rate limited; try again later (IOException)",
)
VERIFICATION_FAILED = (
    -3,
    "Link request error: Device verification failed (AuthorizationFailedException)",
)


def already_exists(identifier: str, account_path: str) -> str:
    """signal-cli's refusal to link an account it has: `identifier` is the
    number, or the ACI of an account without one."""
    return (
        f"The user {identifier} already exists\nDelete "
        f'"{DATA_PATH}/{account_path}" before trying again.'
    )


@dataclass
class FakeAccount:
    aci: str
    number: str | None
    #: The daemon's downloaded attachments by id: the one store every
    #: account shares (`FakeSignalCli.attachments`).
    attachments: dict[str, bytes]
    #: Its file under `DATA_PATH`, as signal-cli numbers them.
    path: str
    #: listGroups items by group id.
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: listContacts items. A direct send adds its recipient, as signal-cli
    #: does (`_share_profile`).
    contacts: list[dict[str, Any]] = field(default_factory=list)
    #: listDevices ids: the phone and signal-cli linked to it, unless set.
    devices: list[int] = field(default_factory=lambda: [1, 2])


class _SseStream(httpx.AsyncByteStream):
    def __init__(
        self,
        fake: FakeSignalCli,
        acis: list[str],
        first: list[bytes],
        queue: asyncio.Queue[bytes | None],
    ) -> None:
        self._fake = fake
        self._acis = acis
        self._first = first
        self._queue = queue

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._first:
            yield chunk
        while True:
            every = self._fake.keepalive_every
            if every is None:
                queued = await self._queue.get()
            else:
                try:
                    queued = await asyncio.wait_for(self._queue.get(), every)
                except TimeoutError:
                    yield b":\n"
                    continue
            if queued is None:
                return
            yield queued

    async def aclose(self) -> None:
        for aci in self._acis:
            self._fake._disconnect(aci, self._queue)


class FakeSignalCli:
    def __init__(
        self,
        *,
        secret: str | None = DAEMON_SECRET,
        version: str = "0.14.11",
        multi_account: bool = True,
        host_rule: bool = False,
    ) -> None:
        self.secret = secret
        self.version = version
        self.multi_account = multi_account
        self.host_rule = host_rule
        self.accounts: dict[str, FakeAccount] = {}
        #: Downloaded attachments by id, for every account.
        self.attachments: dict[str, bytes] = {}
        self._paths = itertools.count(412345)
        #: Every JSON-RPC call, as (method, params as sent).
        self.calls: list[tuple[str, dict[str, Any]]] = []
        #: Every call answered with a result, as (method, params as sent,
        #: result): what a send's timestamp was, as the phone would see it.
        self.results: list[tuple[str, dict[str, Any], Any]] = []
        #: Every event-stream request.
        self.stream_requests: list[httpx.Request] = []
        #: What `finishLink` links next; None makes it give up on the code
        #: as signal-cli does when no phone scans it (`NO_SCAN`).
        self.next_link: tuple[str, str | None] | None = None
        #: Accounts whose device the phone removed: Signal's servers refuse
        #: them, so `finishLink` links them again rather than refusing.
        self.revoked: set[str] = set()
        #: Set to refuse every connection, as a daemon that is down does.
        self.unreachable = False
        #: Set to answer every request with this HTTP status, as a proxy in
        #: front of a daemon still starting does (502).
        self.proxy_status: int | None = None
        #: Seconds between keepalive comments on an idle stream; None for
        #: none.
        self.keepalive_every: float | None = None
        #: When set, `finishLink` waits for it before answering, as the real
        #: one waits on the phone. `finishing` is set once it is waiting.
        self.link_gate: asyncio.Event | None = None
        self.finishing = asyncio.Event()
        #: Each person's own Signal profile name by ACI, as their messages
        #: set it (`message`): what `listContacts` gives as their profile.
        self.profiles: dict[str, str | None] = {}
        self._answers: dict[str, list[dict[str, Any]]] = {}
        self._run = uuid.uuid4().hex[:8]
        self._seq = itertools.count(1)
        self._clock = itertools.count(int(time.time() * 1000), 1_000)
        self._buffer: list[tuple[str, str, dict[str, Any]]] = []
        self._pending: dict[str, list[dict[str, Any]]] = {}
        self._streams: dict[str, list[asyncio.Queue[bytes | None]]] = {}
        self.transport = httpx.MockTransport(self._handle)

    # ── Setting it up ────────────────────────────────────────────────────────

    def add_account(self, aci: str, number: str | None) -> FakeAccount:
        account = FakeAccount(
            aci=aci,
            number=number,
            attachments=self.attachments,
            path=str(next(self._paths)),
        )
        self.accounts[aci] = account
        return account

    def unlink_device(self, aci: str) -> FakeAccount:
        """The phone removed the account's linked device. signal-cli closes
        the account: it is gone from `listAccounts`, calls for it answer
        -32602 and a new stream for it 400. A stream already open for it is
        never ended, and nothing but keepalives reaches it."""
        self.revoked.add(aci)
        return self.accounts.pop(aci)

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return httpx.AsyncClient(transport=self.transport, **kwargs)

    def daemon(self, url: str = DAEMON_URL) -> SignalDaemon:
        return SignalDaemon(
            http=self.client(), streams=self.client(), url=url, secret=self.secret
        )

    def answer(
        self,
        method: str,
        *,
        result: Any = None,
        error: tuple[int, str, Any] | None = None,
    ) -> None:
        """Answer the next call of `method` with `result`, or with the
        JSON-RPC error (code, message, data)."""
        self._answers.setdefault(method, []).append(
            {"error": {"code": error[0], "message": error[1], "data": error[2]}}
            if error is not None
            else {"result": result}
        )

    def timestamp(self) -> int:
        return next(self._clock)

    def sent(self, method: str = "send") -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == method]

    def answered(self, method: str) -> list[tuple[dict[str, Any], Any]]:
        """Each call of `method` that got a result, with that result."""
        return [
            (params, result) for name, params, result in self.results if name == method
        ]

    def connected(self, aci: str) -> bool:
        return bool(self._streams.get(aci))

    # ── Events ───────────────────────────────────────────────────────────────

    def deliver(self, aci: str, envelope: dict[str, Any] | None, **extra: Any) -> None:
        """A message reaching `aci`: straight onto its open stream, or held
        on Signal's servers until one opens."""
        account = self.accounts[aci]
        payload: dict[str, Any] = {"account": account.number or aci, **extra}
        if envelope is not None:
            payload["envelope"] = _named_as_signal_cli_names(account, envelope)
        if self.connected(aci):
            self._push(aci, payload)
        else:
            self._pending.setdefault(aci, []).append(payload)

    def envelopes(self, aci: str) -> list[dict[str, Any]]:
        """Every envelope written to `aci`'s stream, as signal-cli wrote it."""
        return [
            payload["envelope"]
            for _, to, payload in self._buffer
            if to == aci and "envelope" in payload
        ]

    def deliver_raw(self, aci: str, payload: dict[str, Any]) -> None:
        """An event as signal-cli writes it, `account` and all, on `aci`'s
        stream."""
        self._push(aci, payload)

    def deliver_in_flight(self, aci: str, envelope: dict[str, Any]) -> None:
        """A message signal-cli wrote to `aci`'s open stream as the connection
        died: in its buffer under an id, and never read by the client."""
        account = self.accounts[aci]
        if not self.connected(aci):
            raise AssertionError(f"No stream is open for {aci} to lose it on")
        event_id = f"{self._run}-{next(self._seq)}"
        self._buffer.append(
            (event_id, aci, {"account": account.number or aci, "envelope": envelope})
        )

    async def drop_streams(self) -> None:
        for queues in list(self._streams.values()):
            for queue in list(queues):
                queue.put_nowait(None)
        self._streams.clear()
        await asyncio.sleep(0)

    async def restart(self) -> None:
        """A daemon restart: its buffer and run id are new."""
        await self.drop_streams()
        self._run = uuid.uuid4().hex[:8]
        self._seq = itertools.count(1)
        self._buffer.clear()

    def _push(self, aci: str, payload: dict[str, Any]) -> None:
        event_id = f"{self._run}-{next(self._seq)}"
        self._buffer.append((event_id, aci, payload))
        del self._buffer[:-1000]
        for queue in self._streams.get(aci, []):
            queue.put_nowait(_sse(event_id, payload))

    def _disconnect(self, aci: str, queue: asyncio.Queue[bytes | None]) -> None:
        queues = self._streams.get(aci, [])
        if queue in queues:
            queues.remove(queue)

    # ── Envelopes ────────────────────────────────────────────────────────────

    def message(
        self,
        source: str,
        text: str | None,
        *,
        name: str | None = "Alice Example",
        group_id: str | None = None,
        group_type: str = "DELIVER",
        timestamp: int | None = None,
        **data: Any,
    ) -> dict[str, Any]:
        """An envelope carrying a data message from `source`, whose own
        profile name is `name`. Its `sourceName` is that name unless the
        account the message is delivered to has a name for them from the
        phone, as signal-cli's is (`deliver`)."""
        self.profiles[source] = name
        ts = timestamp if timestamp is not None else self.timestamp()
        message: dict[str, Any] = {"timestamp": ts, "message": text, **data}
        if group_id is not None:
            message["groupInfo"] = {
                "groupId": group_id,
                "groupName": "Team",
                "revision": 1,
                "type": group_type,
            }
        return {
            "source": source,
            "sourceNumber": None,
            "sourceUuid": source,
            "sourceName": name,
            "sourceDevice": 1,
            "timestamp": ts,
            "serverReceivedTimestamp": ts + 10,
            "serverDeliveredTimestamp": ts + 20,
            "dataMessage": message,
        }

    def note_to_self(self, aci: str, text: str) -> dict[str, Any]:
        """What the phone sending `text` to Note to Self looks like."""
        ts = self.timestamp()
        account = self.accounts[aci]
        return {
            "source": aci,
            "sourceNumber": account.number,
            "sourceUuid": aci,
            "sourceName": "Team phone",
            "sourceDevice": 1,
            "timestamp": ts,
            "syncMessage": {
                "sentMessage": {
                    "destination": account.number or aci,
                    "destinationNumber": account.number,
                    "destinationUuid": aci,
                    "timestamp": ts,
                    "message": text,
                }
            },
        }

    def group(
        self,
        aci: str,
        group_id: str,
        *,
        members: list[str],
        pending: list[str] | None = None,
        name: str = "Team",
        member: bool = True,
    ) -> dict[str, Any]:
        item = {
            "id": group_id,
            "name": name,
            "isMember": member,
            "isBlocked": False,
            "members": [{"number": None, "uuid": m} for m in members]
            + ([{"number": None, "uuid": aci}] if member else []),
            "pendingMembers": [{"number": None, "uuid": p} for p in pending or []],
        }
        self.accounts[aci].groups[group_id] = item
        return item

    # ── The daemon ───────────────────────────────────────────────────────────

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("Connection refused", request=request)
        if self.proxy_status is not None:
            return httpx.Response(self.proxy_status)
        if self.secret is not None and request.headers.get("authorization") != (
            f"Bearer {self.secret}"
        ):
            return httpx.Response(401)
        if (
            self.host_rule
            and request.headers.get("host", "").split(":")[0] != "localhost"
        ):
            return httpx.Response(421)
        if request.url.path == "/api/v1/rpc" and request.method == "POST":
            body = json.loads(request.content)
            if body.get("method") == "finishLink":
                self.finishing.set()
                if self.link_gate is not None:
                    await self.link_gate.wait()
            return self._rpc(body)
        if request.url.path == "/api/v1/events" and request.method == "GET":
            return self._events(request)
        if request.url.path == "/api/v1/check":
            return httpx.Response(200)
        return httpx.Response(404)

    def _events(self, request: httpx.Request) -> httpx.Response:
        self.stream_requests.append(request)
        wanted = request.url.params.get("account")
        if not self.multi_account:
            acis = [next(iter(self.accounts))]
        elif not wanted:
            acis = list(self.accounts)
        else:
            account = self._account(wanted)
            if account is None:
                return httpx.Response(400)
            acis = [account.aci]
        first: list[bytes] = []
        last = request.headers.get("last-event-id")
        replay = [
            (event_id, payload)
            for event_id, owner, payload in self._buffer
            if owner in acis
        ]
        if last is not None and last.startswith(f"{self._run}-"):
            seq = int(last.split("-", 1)[1])
            replay = [(i, p) for i, p in replay if int(i.split("-", 1)[1]) > seq]
        elif last is None:
            replay = []
        first.extend(_sse(event_id, payload) for event_id, payload in replay)
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        for aci in acis:
            self._streams.setdefault(aci, []).append(queue)
            for payload in self._pending.pop(aci, []):
                event_id = f"{self._run}-{next(self._seq)}"
                self._buffer.append((event_id, aci, payload))
                first.append(_sse(event_id, payload))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_SseStream(self, acis, first, queue),
        )

    def _account(self, identifier: str | None) -> FakeAccount | None:
        if identifier is None:
            return None
        aci = normalize_aci(identifier)
        for account in self.accounts.values():
            if account.aci == aci or (account.number and account.number == identifier):
                return account
        return None

    def _rpc(self, body: dict[str, Any]) -> httpx.Response:
        method = body["method"]
        params = dict(body.get("params") or {})
        self.calls.append((method, dict(params)))
        sent = dict(params)
        answers = self._answers.get(method)
        if answers:
            outcome = answers.pop(0)
            if "result" in outcome:
                self.results.append((method, sent, outcome["result"]))
            return _reply(body["id"], outcome)
        try:
            result = self._run_method(method, params)
        except _RpcError as error:
            return _reply(
                body["id"],
                {"error": {"code": error.code, "message": error.message, "data": None}},
            )
        self.results.append((method, sent, result))
        return _reply(body["id"], {"result": result})

    def _run_method(self, method: str, params: dict[str, Any]) -> Any:
        if method == "version":
            return {"version": self.version}
        if method == "listAccounts":
            if not self.multi_account:
                raise _RpcError(-32601, "Method not implemented")
            return [{"number": a.number, "aci": a.aci} for a in self.accounts.values()]
        if method == "startLink":
            return {"deviceLinkUri": "sgnl://linkdevice?uuid=fake&pub_key=fake"}
        if method == "finishLink":
            if self.next_link is None:
                raise _RpcError(*NO_SCAN)
            aci, number = self.next_link
            held = self.accounts.get(aci)
            if held is not None and aci not in self.revoked:
                raise _RpcError(-1, already_exists(number or aci, held.path))
            self.revoked.discard(aci)
            self.add_account(aci, number)
            return {"number": number, "aci": aci}
        identifier = params.pop("account", None)
        account = self._account(identifier)
        if account is None and method == "deleteLocalAccountData":
            if identifier is None:
                raise _RpcError(-32602, "Method requires account parameter")
            return {}
        if account is None:
            if identifier is not None or len(self.accounts) != 1:
                raise _RpcError(-32602, "Specified account does not exist")
            account = next(iter(self.accounts.values()))
        return self._account_method(account, method, params)

    def _list_contacts(
        self, account: FakeAccount, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """signal-cli 0.14.11's `listContacts`: the account's contacts, or
        only the `recipient`s among them, or with `allRecipients` every one
        of those it has heard of; each with the profile it holds for them."""
        listed = {str(c.get("uuid")): c for c in account.contacts}
        wanted = params.get("recipient")
        if not wanted:
            found = list(account.contacts)
        else:
            found = [
                listed.get(r) or {"number": None, "uuid": r, "name": ""}
                for r in wanted
                if r in listed or (params.get("allRecipients") and r in self.profiles)
            ]
        return [
            c
            if "profile" in c
            else {
                **c,
                "profile": {"givenName": name, "familyName": None}
                if (name := self.profiles.get(str(c.get("uuid"))))
                else None,
            }
            for c in found
        ]

    def _account_method(
        self, account: FakeAccount, method: str, params: dict[str, Any]
    ) -> Any:
        if method == "deleteLocalAccountData":
            if not params.get("ignoreRegistered"):
                raise _RpcError(
                    -1,
                    "Not deleting account, it is still registered. Use "
                    "--ignore-registered to delete it anyway.",
                )
            del self.accounts[account.aci]
            return {}
        if method in ("send", "sendPollCreate"):
            group_id = params.get("groupId")
            if group_id is not None:
                group = account.groups.get(group_id)
                if group is None:
                    raise _RpcError(-1, f"Group not found: {group_id}")
                if not group["isMember"]:
                    raise _RpcError(
                        -1,
                        f"User is not a member in group: {group['name']} ({group_id})",
                    )
                recipients = [
                    m["uuid"] for m in group["members"] if m["uuid"] != account.aci
                ]
            else:
                recipients = list(params.get("recipient") or [])
                _share_profile(account, recipients)
            return {
                "timestamp": self.timestamp(),
                "results": [
                    {
                        "recipientAddress": {
                            "uuid": r,
                            "number": None,
                            "username": None,
                        },
                        "type": "SUCCESS",
                    }
                    for r in recipients
                ],
            }
        if method == "listGroups":
            wanted = params.get("groupId")
            groups = list(account.groups.values())
            if wanted:
                groups = [g for g in groups if g["id"] in wanted]
            return groups
        if method == "updateGroup":
            group = account.groups[params["groupId"]]
            pending = [p for p in group["pendingMembers"] if p["uuid"] != account.aci]
            if len(pending) != len(group["pendingMembers"]):
                group["pendingMembers"] = pending
                group["members"].append({"number": None, "uuid": account.aci})
                group["isMember"] = True
            return {"timestamp": self.timestamp()}
        if method == "quitGroup":
            group = account.groups.get(params["groupId"])
            if group is not None:
                group["isMember"] = False
                group["members"] = [
                    m for m in group["members"] if m["uuid"] != account.aci
                ]
                group["pendingMembers"] = [
                    p for p in group["pendingMembers"] if p["uuid"] != account.aci
                ]
            return {"timestamp": self.timestamp(), "results": []}
        if method == "listContacts":
            return self._list_contacts(account, params)
        if method == "listDevices":
            return [
                {"id": d, "name": None, "createdTimestamp": 0, "lastSeenTimestamp": 0}
                for d in account.devices
            ]
        if method == "getAttachment":
            data = self.attachments.get(params["id"])
            if data is None:
                raise _RpcError(
                    -1, f"Could not find attachment with ID: {params['id']}"
                )
            return {"data": base64.b64encode(data).decode()}
        if method in (
            "sendReaction",
            "sendReceipt",
            "sendTyping",
            "remoteDelete",
            "sendPollTerminate",
        ):
            return {"timestamp": self.timestamp(), "results": []}
        if method in ("removeContact", "getUserStatus"):
            return []
        raise _RpcError(-32601, "Method not implemented")


def _phone_label(contact: Mapping[str, Any]) -> str | None:
    """What signal-cli 0.14.11 names someone by before their profile name
    (`getContactOrProfileName`): the nickname the phone gave them, then their
    name in its address book."""
    for keys in (("nickGivenName", "nickFamilyName"), ("givenName", "familyName")):
        label = " ".join(str(contact[k]) for k in keys if contact.get(k))
        if label:
            return label
    return contact.get("name") or None


def _named_as_signal_cli_names(
    account: FakeAccount, envelope: dict[str, Any]
) -> dict[str, Any]:
    source = envelope.get("sourceUuid")
    for contact in account.contacts:
        if contact.get("uuid") == source and (label := _phone_label(contact)):
            return {**envelope, "sourceName": label}
    return envelope


def _share_profile(account: FakeAccount, recipients: list[str]) -> None:
    """What signal-cli 0.14.11 does on every direct send
    (`SendHelper.sendMessage`): turns profile sharing on with the recipient,
    which lists them among the account's contacts, with no name from the
    phone."""
    listed = {str(c.get("uuid")) for c in account.contacts}
    for recipient in recipients:
        if recipient not in listed:
            account.contacts.append(
                {"number": None, "uuid": recipient, "profileSharing": True}
            )


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _reply(request_id: Any, outcome: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": request_id, **outcome})


def _sse(event_id: str, payload: dict[str, Any]) -> bytes:
    return f"id:{event_id}\nevent:receive\ndata:{json.dumps(payload)}\n\n".encode()


# ── Over real HTTP ──────────────────────────────────────────────────────────


class _Server(uvicorn.Server):
    """uvicorn without its signal handlers, which belong to the test run."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


class _Asgi:
    """The fake as an ASGI app: each request handed to it as httpx would
    have sent it, and its answer written back, an event stream until either
    end closes it."""

    def __init__(self, fake: FakeSignalCli) -> None:
        self._fake = fake

    async def __call__(
        self, scope: dict[str, Any], receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            raise RuntimeError(f"The fake signal-cli serves HTTP, not {scope['type']}")
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        headers = [
            (name.decode("latin-1"), value.decode("latin-1"))
            for name, value in scope["headers"]
        ]
        host = dict(headers).get("host", "localhost")
        query = scope["query_string"].decode("latin-1")
        url = f"http://{host}{scope['path']}" + (f"?{query}" if query else "")
        response = await self._fake._handle(
            httpx.Request(scope["method"], url, headers=headers, content=body)
        )
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": [
                    (name.encode("latin-1"), value.encode("latin-1"))
                    for name, value in response.headers.multi_items()
                ],
            }
        )
        if isinstance(response.stream, _SseStream):
            await _stream(response.stream, receive, send)
            return
        await send({"type": "http.response.body", "body": response.content})


async def _stream(stream: _SseStream, receive: Receive, send: Send) -> None:
    """Write `stream` until it ends or the client goes away; either way the
    fake learns the stream is closed, as signal-cli does."""

    async def pump() -> None:
        async for chunk in stream:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def gone() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass

    tasks = [asyncio.create_task(pump()), asyncio.create_task(gone())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await stream.aclose()


@asynccontextmanager
async def served_over_http(fake: FakeSignalCli) -> AsyncIterator[str]:
    """`fake` behind a real HTTP server on a loopback port; yields its
    address. Its event streams are ended before the server stops."""
    server = _Server(
        uvicorn.Config(
            _Asgi(fake),
            host="127.0.0.1",
            port=0,
            lifespan="off",
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        if serving.done():
            await serving
            raise RuntimeError("The fake signal-cli's server stopped as it started")
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await fake.drop_streams()
        server.should_exit = True
        await serving
