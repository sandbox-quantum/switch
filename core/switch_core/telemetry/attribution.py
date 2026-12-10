"""What an event came through, and which person caused it.

Every event carries a `source`, added by the service the way it adds
`deployment_kind`: where the work that caused it came from.

- `console`: a request from Switch Console.
- `web`: a request from the web dashboard.
- `agent`: an agent acting, over MCP or the agent HTTP API, or an agent
  controller.
- `messaging_app`: something a messaging platform delivered (a Slack message,
  a Teams join).
- `api`: any other HTTP caller: a script, a CLI tool, a registration key.
- `system`: Switch's own background work, which no request caused.

The person is the signed-in account a request acts for, and is never sent as
is: the service turns it into the deployment's pseudonym for that person
(`telemetry/pseudonyms.py`). Someone acting from a messaging app also carries
the chat account they acted from, so a person with no Switch account is still
one person in the counts rather than part of the server.

**Bound to the task that bound it.** A binding is honoured only in the task
that made it. Work a request hands to a task of its own (a bridge it starts,
a queue's worker) outlives the request and is not the person's doing, and a
task inherits its creator's context variables, so without this a bridge
started from the dashboard would report every Slack message as the web's,
done by whoever added the connector. Work that has to report on behalf of a
request from another task captures the attribution where the request still
holds it (:func:`current_attribution`) and passes it along.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Literal, get_args

from starlette.types import ASGIApp, Receive, Scope, Send

from switch_core.logging_context import restore_unless_finalising

Source = Literal["console", "web", "agent", "messaging_app", "api", "system"]
SOURCES: tuple[Source, ...] = get_args(Source)

# The property every event carries for it, reserved like `deployment_kind`.
SOURCE_PROPERTY = "source"

# Sent, as true, on an event credited to a person who did not do it just now
# (`Attribution.on_behalf`); left out otherwise, so a count of active people is
# every person event without it.
ON_BEHALF_PROPERTY = "on_behalf"

# The header Switch Console and the web dashboard name themselves with. An
# attribution, not a credential: anyone can send it, so nothing may be
# authorised on it.
CLIENT_HEADER = "X-Switch-Client"
_CLIENT_HEADER = CLIENT_HEADER.lower().encode()
_NAMED_CLIENTS: dict[str, Source] = {"console": "console", "web": "web"}

# Sent by every Console release since CHOO-2893, but only to a server it
# manages (`console-identity.ts`).
_CONSOLE_ID_HEADER = b"x-switch-console-id"


@dataclass(frozen=True)
class Attribution:
    source: Source
    # The Switch account id of the person who caused the event, or None.
    person: str | None
    # The chat account a person caused it from, when they did it on a
    # messaging app: `chat_account_key`, never the platform's own id. Most
    # people on a messaging app have no Switch account, and this is how they
    # are counted at all (`pseudonyms.Pseudonyms.chat_device_id`). Never set
    # for an app or a bot posting there.
    chat_account: str | None = None
    # The browser a signed-out (or signed-in) dashboard visitor is using: the
    # random id the dashboard keeps for 30 days, only ever hashed
    # (`Pseudonyms.browser_device_id`). It lets a visit before sign-in join the
    # person's account once they sign in.
    browser: str | None = None
    # The event is about `person` but they did not do it just now: their agent
    # connecting or taking a turn, a session started for them, their cloud
    # machine, an admin adding them. Counted as theirs, never as them being
    # active (`ON_BEHALF_PROPERTY`).
    on_behalf: bool = False


def chat_account_key(bridge_id: str, external_user_id: str) -> str:
    """The key a chat account is known by in telemetry: the connection it is
    on and the platform's id for it there, which together name one account
    and are only ever hashed (`Pseudonyms.chat_device_id`), never sent."""
    return f"{bridge_id}:{external_user_id}"


SYSTEM = Attribution(source="system", person=None)


@dataclass(frozen=True)
class _Binding:
    attribution: Attribution
    task: asyncio.Task[object] | None


_binding: ContextVar[_Binding | None] = ContextVar(
    "switch_telemetry_attribution", default=None
)


def _current_task() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def current_attribution() -> Attribution:
    """The attribution bound in this task, or `system` when there is none."""
    binding = _binding.get()
    if binding is None or binding.task is not _current_task():
        return SYSTEM
    return binding.attribution


@contextmanager
def attributed(
    source: Source,
    *,
    person: str | None,
    chat_account: str | None = None,
    on_behalf: bool = False,
) -> Iterator[None]:
    """Attribute what this task reports inside the block to `source` and
    `person`, to the chat account they acted from, if they did, and as done on
    their behalf rather than by them, if it was."""
    token = _binding.set(
        _Binding(
            Attribution(
                source=source,
                person=person,
                chat_account=chat_account,
                on_behalf=on_behalf,
            ),
            _current_task(),
        )
    )
    with restore_unless_finalising(lambda: _binding.reset(token)):
        yield


@contextmanager
def attributed_to_person(person: str) -> Iterator[None]:
    """Name the person this task acts for inside the block, keeping the source
    it came through."""
    with attributed(current_attribution().source, person=person):
        yield


def credited_to(owner: str | None) -> Attribution:
    """An event about something of `owner`'s (their agent, their session,
    their buddy), reported as theirs through whatever this task came through:
    on their behalf unless this task is their own request."""
    doing = current_attribution()
    return Attribution(
        source=doing.source,
        person=owner,
        on_behalf=owner is not None and doing.person != owner,
    )


def bind_person(person: str) -> None:
    """Name the person this task acts for, until the task ends.

    For a dependency that authenticates and returns, rather than wrapping the
    route: the binding lasts for the rest of the request's task, which is the
    request.
    """
    _binding.set(
        _Binding(replace(current_attribution(), person=person), _current_task())
    )


def bind_sender(person: str | None, chat_account: str | None) -> None:
    """Name who sent the message this task is handling, until the task ends:
    the Switch account and the chat account (`chat_account_key`) of a
    person's message arriving from a messaging app, or neither for one that
    is no person's. Both at once, always, so nothing from a message handled
    earlier in the task can be left on this one: a chat account reported
    beside the wrong account is merged into it for good."""
    _binding.set(
        _Binding(
            replace(current_attribution(), person=person, chat_account=chat_account),
            _current_task(),
        )
    )


def source_of_request(headers: Mapping[bytes, bytes]) -> Source:
    """Where an HTTP request came from, by what it says and how it looks.

    Console and the dashboard name themselves (`X-Switch-Client`). A request
    that does not is read by its shape, for the Console releases that predate
    the header: they still send their id to a server they manage, run their
    sign-in in an Electron window, and make every other call from Node.
    Anything else a browser sent is the dashboard, and the rest is some other
    program calling the API. An agent's own requests are attributed where it
    is authenticated, not here.
    """
    named = headers.get(_CLIENT_HEADER, b"").decode("latin-1").strip().lower()
    if source := _NAMED_CLIENTS.get(named):
        return source
    if _CONSOLE_ID_HEADER in headers:
        return "console"
    agent = headers.get(b"user-agent", b"").decode("latin-1")
    if "Electron/" in agent or agent.startswith(("node", "undici")):
        return "console"
    if b"sec-fetch-mode" in headers or agent.startswith("Mozilla/"):
        return "web"
    return "api"


class TelemetryAttributionMiddleware:
    """Attributes what a request reports to where it came from.

    Plain ASGI, so the route runs in the task that made the binding.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        source = source_of_request(dict(scope.get("headers", [])))
        with attributed(source, person=None):
            await self.app(scope, receive, send)
