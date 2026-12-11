"""`post_rich` / `update_rich` on the base adapter: the fallback every
platform without a card or activity renderer of its own gets for free.

`SlackAdapter`'s own overrides are exercised through the existing turn and
card tests (`test_session_activity.py`, `test_session_slack_requests.py`) —
they already run real Block Kit through `post_blocks` / `update_blocks`. This file is the seam itself: what a
platform gets if it implements nothing beyond the port.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any, ClassVar

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    MessagePartlySent,
    PlatformAdapter,
    PlatformThrottled,
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.session.renderers import (
    MARKDOWN,
    RequestReference,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    request_record,
    turn_summary,
)
from switch_core.db.models import ApprovalRequest
from switch_core.session_activity.cards import approval_request
from switch_core.sessions.contract import DecidedBy

from .session_fixtures import _item, _turn, open_request


class _BareAdapter(PlatformAdapter):
    """Concrete only so it can be instantiated: `post_rich` / `update_rich`
    are what is under test, and nothing else here is called.

    `send_message` / `update_message` are configurable per test, because the
    whole point of this port is that they behave differently across real
    adapters — some return `None` on failure, some raise (Teams does), and
    this base has to turn either into `RichContentFailed`.
    """

    display_name: ClassVar[str] = "Stub"

    def __init__(
        self,
        *,
        send: Callable[[str], str | None] | None = None,
        update: Callable[[str], None] | None = None,
        translate: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__()
        self._send = send or (lambda _content: "C1:1.0")
        self._update = update or (lambda _content: None)
        self._translate = translate or (lambda content: content)
        self.sent: list[tuple[str, str, str, str | None]] = []
        self.updated: list[tuple[str, str, str]] = []

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
    ) -> str | None:
        self.sent.append((channel_id, sender_name, content, thread_root_id))
        return self._send(content)

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        self.updated.append((channel_id, message_ref, new_content))
        self._update(new_content)

    def _render_outbound(self, content: str) -> str:
        return self._translate(content)

    async def start(self, *a: Any, **k: Any) -> Any: ...
    async def stop(self, *a: Any, **k: Any) -> Any: ...
    async def delete_message(self, *a: Any, **k: Any) -> Any: ...
    async def send_typing(self, *a: Any, **k: Any) -> Any: ...
    async def create_channel(self, *a: Any, **k: Any) -> Any: ...
    async def get_channel_type(self, *a: Any, **k: Any) -> Any: ...
    async def get_channel_agent_names(self, *a: Any, **k: Any) -> Any: ...
    async def add_agents_to_channel(self, *a: Any, **k: Any) -> Any: ...
    async def add_users_to_channel(self, *a: Any, **k: Any) -> Any: ...
    async def create_agent_identity(self, agent: AgentIdentity) -> None: ...
    async def remove_agent_identity(self, agent: AgentIdentity) -> None: ...
    def translate_inbound(self, *a: Any, **k: Any) -> Any: ...


def _rich_escape(adapter: _BareAdapter) -> Callable[[str], str]:
    """The same pipeline `rich_fallback_text` composes internally, rebuilt
    from the public methods so a test can predict its output without
    reaching into a private one."""
    return lambda label: adapter.translate_outbound(
        adapter.escape_label_for_body(label)
    )


async def _request_card() -> RequestCard:
    request = open_request()
    return RequestCard(request, RequestReference(token="tok", handle="R1"))


async def test_post_rich_falls_back_to_the_turn_summary() -> None:
    adapter = _BareAdapter()
    items = [_item(kind="assistant-message", title="", text="Looking now.")]
    turn = _turn("running")

    ref = await adapter.post_rich("C1", "agent", TurnActivity(items, turn))

    assert ref == "C1:1.0"
    assert len(adapter.sent) == 1
    channel_id, sender_name, content, thread_root_id = adapter.sent[0]
    assert channel_id == "C1"
    assert sender_name == "agent"
    assert thread_root_id is None
    assert content == turn_summary(
        items, turn, escape=_rich_escape(adapter), limit=adapter.rich_fallback_limit()
    )


async def test_post_rich_raises_when_the_platform_returns_none() -> None:
    """Slack's own `send_message` swallows `SlackApiError` this way."""
    adapter = _BareAdapter(send=lambda _content: None)
    items = [_item(kind="assistant-message", title="", text="Looking now.")]

    with pytest.raises(RichContentFailed) as excinfo:
        await adapter.post_rich("C1", "agent", TurnActivity(items, _turn("running")))

    assert "C1" in str(excinfo.value)
    assert excinfo.value.text  # the text it tried to send is still to hand


async def test_post_rich_raises_when_the_platform_raises() -> None:
    """Teams' `send_message` raises rather than returning `None`, on any
    non-2xx status — the base has to turn that into `RichContentFailed` too,
    not just a `None` return."""

    def _explode(_content: str) -> str | None:
        raise RuntimeError("bot_connector_error: 500")

    adapter = _BareAdapter(send=_explode)
    items = [_item(kind="assistant-message", title="", text="Looking now.")]

    with pytest.raises(RichContentFailed) as excinfo:
        await adapter.post_rich("C1", "agent", TurnActivity(items, _turn("running")))

    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert excinfo.value.text


async def test_update_rich_falls_back_the_same_way() -> None:
    adapter = _BareAdapter()
    items = [_item(kind="assistant-message", title="", text="Looking now.")]
    turn = _turn("completed")

    await adapter.update_rich("C1", "agent", "C1:1.0", TurnActivity(items, turn), None)

    assert len(adapter.updated) == 1
    channel_id, message_ref, content = adapter.updated[0]
    assert channel_id == "C1"
    assert message_ref == "C1:1.0"
    assert content == turn_summary(
        items, turn, escape=_rich_escape(adapter), limit=adapter.rich_fallback_limit()
    )


async def test_update_rich_does_not_raise_when_the_platform_only_swallows() -> None:
    """Discord and (mostly) Telegram log their own update failure and return
    normally — there is nothing here for the base to detect or raise on, which
    is the existing runtime-status contract. A platform that publishes SDK
    sessions cannot leave it there and overrides this seam to raise; Mattermost
    does, and its own tests cover it."""
    adapter = _BareAdapter()
    items = [_item(kind="assistant-message", title="", text="Looking now.")]

    await adapter.update_rich(
        "C1", "agent", "C1:1.0", TurnActivity(items, _turn("completed")), None
    )


async def test_update_rich_raises_when_the_platform_raises() -> None:
    """Teams' `update_message` raises `RuntimeError` / a connector error on
    failure instead of swallowing it — `update_rich` must not let that
    through raw, or the redraw-failure fallback that catches
    `RichContentFailed` never runs."""

    def _explode(_content: str) -> None:
        raise RuntimeError("bot_connector_error: 429")

    adapter = _BareAdapter(update=_explode)
    items = [_item(kind="assistant-message", title="", text="Looking now.")]

    with pytest.raises(RichContentFailed) as excinfo:
        await adapter.update_rich(
            "C1", "agent", "C1:1.0", TurnActivity(items, _turn("completed")), None
        )

    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert excinfo.value.text


async def test_the_fallback_budget_survives_translate_outbound_expanding_it() -> None:
    """A budget cut before `translate_outbound` can be blown open by it —
    Telegram's turns one `&` into `&amp;`, five characters. The cut has to
    account for the platform's own rendering, not just `escape_label_for_body`.
    """

    def _html_escape(content: str) -> str:
        return content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    adapter = _BareAdapter(translate=_html_escape)
    items = [_item(kind="assistant-message", title="", text="&" * 2000)]

    await adapter.post_rich("C1", "agent", TurnActivity(items, _turn("running")))

    content = adapter.sent[0][2]
    assert len(content) <= adapter.rich_fallback_limit()
    # The expansion actually happened, so this is exercising the real risk
    # rather than a no-op escape.
    assert "&amp;" in content


async def test_a_request_card_falls_back_to_a_form_that_can_be_answered() -> None:
    """A card the platform cannot draw as buttons still has to be answerable.

    The typed-answer grammar is the whole fallback: without the handle and an
    example of what to type, a reader is looking at a question with no way to
    reply to it.
    """
    adapter = _BareAdapter()
    content = await _request_card()

    ref = await adapter.post_rich("C1", "agent", content)

    assert ref == "C1:1.0"
    text = adapter.sent[0][2]
    assert "`R1`" in text
    assert "Reply with `R1` and your choice, e.g. `R1 1`." in text
    assert "1." in text
    assert content.request.content.title in text


async def test_a_settled_request_says_what_was_decided_rather_than_how_to_answer() -> (
    None
):
    """The form is for answering. Once it is answered it is a record, and
    telling a reader to reply to it would be inviting them to answer twice."""
    adapter = _BareAdapter()
    card = await _request_card()
    content = replace(
        card, request=card.request.model_copy(update={"state": "resolved"})
    )

    await adapter.post_rich("C1", "agent", content)

    text = adapter.sent[0][2]
    assert "Reply with" not in text


def test_rich_fallback_limit_defaults_to_discords() -> None:
    assert _BareAdapter().rich_fallback_limit() == 2000


def _answered_card() -> RequestCard:
    row = ApprovalRequest(
        agent_id="agent",
        session_id="session",
        request_id="req-1",
        turn_id="turn-1",
        kind="approval",
        title="Write the file?",
        detail=None,
        options=[
            {"id": "allow", "label": "Allow", "decision": "accept"},
            {"id": "deny", "label": "Deny", "decision": "decline"},
        ],
        questions=[],
        state="answered",
        answer="allow",
        answers=None,
        expires_at=None,
    )
    decided_by = DecidedBy(actor_id="Ada", surface="console", command_id="req-1")
    return RequestCard(
        approval_request(row, decided_by), RequestReference(token="tok", handle="A1")
    )


async def test_a_requests_outcome_is_its_record_line_replied_beside_the_card() -> None:
    """For a platform that cannot redraw a settled card: one line under it,
    in the card's thread, saying what was decided and by whom."""
    adapter = _BareAdapter()
    card = _answered_card()

    ref = await adapter.post_request_outcome("C1", "agent", card, "C1:card", "C1:root")

    assert ref == "C1:1.0"
    [(channel_id, sender_name, content, thread_root_id)] = adapter.sent
    assert (channel_id, sender_name, thread_root_id) == ("C1", "agent", "C1:root")
    assert content == request_record(
        card.request,
        card.reference,
        escape=_rich_escape(adapter),
        limit=adapter.rich_fallback_limit(),
        markup=MARKDOWN,
        responder=None,
    )
    assert content.startswith("Approved by Ada from the console · Allow")
    assert content.endswith("request `A1`")


async def test_a_requests_outcome_outside_a_thread_replies_to_the_card() -> None:
    adapter = _BareAdapter()

    await adapter.post_request_outcome("C1", "agent", _answered_card(), "C1:card", None)

    assert adapter.sent[0][3] == "C1:card"


@pytest.mark.parametrize("fails", ["returns None", "raises", "never connects"])
async def test_a_requests_outcome_that_does_not_land_raises(fails: str) -> None:
    def _send(_content: str) -> str | None:
        if fails == "raises":
            raise RuntimeError("bot_connector_error: 500")
        if fails == "never connects":
            raise httpx.ConnectError("connection refused")
        return None

    adapter = _BareAdapter(send=_send)

    with pytest.raises(RichContentFailed) as excinfo:
        await adapter.post_request_outcome(
            "C1", "agent", _answered_card(), "C1:card", None
        )

    assert "A1" in str(excinfo.value)
    assert excinfo.value.text.endswith("request `A1`")


async def test_a_requests_outcome_that_may_have_landed_is_not_called_a_failure() -> (
    None
):
    """A failure is sent again, and a reply whose answer never came may be
    there already."""

    def _no_answer(_content: str) -> str | None:
        raise httpx.ReadTimeout("no answer")

    adapter = _BareAdapter(send=_no_answer)

    with pytest.raises(httpx.ReadTimeout):
        await adapter.post_request_outcome(
            "C1", "agent", _answered_card(), "C1:card", None
        )


async def test_a_requests_outcome_the_platform_holds_back_says_how_long() -> None:
    def _throttled(_content: str) -> str | None:
        raise PlatformThrottled("slow down", retry_after=7.0)

    adapter = _BareAdapter(send=_throttled)

    with pytest.raises(RichContentThrottled) as excinfo:
        await adapter.post_request_outcome(
            "C1", "agent", _answered_card(), "C1:card", None
        )

    assert excinfo.value.retry_after == 7.0


async def test_a_requests_outcome_sent_in_part_is_not_called_a_failure() -> None:
    """A failure is sent again, and the part already there would show twice."""

    def _partly(_content: str) -> str | None:
        raise MessagePartlySent(
            platform="Stub", first_ref="C1:1.0", delivered=1, total=2
        )

    adapter = _BareAdapter(send=_partly)

    with pytest.raises(MessagePartlySent):
        await adapter.post_request_outcome(
            "C1", "agent", _answered_card(), "C1:card", None
        )
