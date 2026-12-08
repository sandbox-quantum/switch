"""An agent's card (`ui_spec`) drawn as an Adaptive Card under the agent's
header, posted with its body as the preview, and its buttons pressed and
settled."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from switch_core.bridges.agent.agent_change_requests import again_card, notice_card
from switch_core.bridges.collaboration.adapter import (
    CardRefused,
    CardRejectedError,
    PlatformRefused,
)
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.teams import adapter as teams_adapter
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsStillThrottled,
)
from switch_core.bridges.collaboration.teams.cards import (
    CARD_BUTTON_VERB,
    ui_spec_elements,
)
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorClient,
    BotConnectorNotInConversation,
    BotConnectorRefused,
    BotConnectorThrottled,
    BotConnectorUnavailable,
    checked_payload,
)
from switch_core.ui_spec import UISpec, answerer_name, parse_ui_spec

from .test_teams_card_buttons import PRESS_TAKEN
from .test_teams_clients import _FakeTokens
from .test_teams_sdk_only import AGENT, CHANNEL, ROOT, SERVICE_URL, _Connector, _teams

CONVERSATION = f"{CHANNEL};messageid={ROOT}"


def _el(kind: str, children: list[str] | None = None, **props: Any) -> dict[str, Any]:
    return {"type": kind, "props": props, "children": children or []}


def _spec(elements: dict[str, Any], root_children: list[str], **card: Any) -> UISpec:
    return parse_ui_spec(
        {
            "root": "card",
            "elements": {"card": _el("Card", root_children, **card), **elements},
        }
    )


FULL = _spec(
    {
        "intro": _el("Text", content="**All** green"),
        "quiet": _el("Text", content="checked 5m ago", style="muted"),
        "loud": _el("Text", content="Ship it", style="bold"),
        "sec": _el("Section", ["f", "div", "img"]),
        "f": _el("Fields", ["f1"]),
        "f1": _el("Field", label="Status", value=3),
        "div": _el("Divider"),
        "img": _el("Image", url="https://example.com/a.png", alt="graph"),
        "tbl": _el(
            "Table",
            headers=["Service", "p95"],
            rows=[["api", 120], ["web", "80"]],
            align=["left", "right"],
            caption="last hour",
        ),
        "pie": _el(
            "Chart",
            title="Share",
            chart={"type": "pie", "segments": [{"label": "a", "value": 3}]},
        ),
        "bar": _el(
            "Chart",
            title="Load",
            chart={
                "type": "bar",
                "categories": ["Mon", "Tue"],
                "series": [{"name": "req", "values": [1, 2.5]}],
                "xLabel": "Day",
            },
        ),
        "act": _el("Actions", ["go", "stop", "doc"]),
        "go": _el("Button", id="go", label="Go", style="primary", value="g"),
        "stop": _el("Button", id="stop", label="Stop", style="danger"),
        "doc": _el("LinkButton", label="Docs", url="https://example.com/docs"),
    },
    ["intro", "quiet", "loud", "sec", "tbl", "pie", "bar", "act"],
    title="Status",
    subtitle="nightly",
    imageUrl="https://example.com/logo.png",
)

BUTTONS = _spec(
    {
        "a1": _el("Actions", ["go"]),
        "go": _el("Button", id="go", label="Go", value="g"),
        "a2": _el("Actions", ["no"]),
        "no": _el("Button", id="no", label="No"),
    },
    ["a1", "a2"],
    title="Pick",
)


def _elements(spec: UISpec) -> list[dict[str, Any]]:
    adapter, _ = _teams()
    return ui_spec_elements(spec, adapter._card_text)


def _card(activity: dict[str, Any]) -> dict[str, Any]:
    return dict(activity["attachments"][0]["content"])


def test_every_component_draws_as_its_element() -> None:
    els = _elements(FULL)

    assert [e["type"] for e in els] == [
        "TextBlock",
        "TextBlock",
        "Image",
        "TextBlock",
        "TextBlock",
        "TextBlock",
        "FactSet",
        "Image",
        "Table",
        "TextBlock",
        "Chart.Pie",
        "Chart.VerticalBar.Grouped",
        "ActionSet",
    ]
    title, subtitle, logo, intro, quiet, loud, facts, img, table, caption = els[:10]
    assert title["text"] == "Status"
    assert (title["size"], title["weight"]) == ("Large", "Bolder")
    assert subtitle["isSubtle"] is True
    assert logo == {
        "type": "Image",
        "url": "https://example.com/logo.png",
        "altText": "Status",
    }
    assert intro["text"] == "**All** green" and "isSubtle" not in intro
    assert quiet["isSubtle"] is True
    assert loud["weight"] == "Bolder"
    assert facts["facts"] == [{"title": "Status", "value": "3"}]
    # The Divider is the separator above the element after it.
    assert img["separator"] is True and "separator" not in facts
    assert img["altText"] == "graph"

    assert [c["horizontalCellContentAlignment"] for c in table["columns"]] == [
        "Left",
        "Right",
    ]
    assert [
        [cell["items"][0]["text"] for cell in row["cells"]] for row in table["rows"]
    ] == [["Service", "p95"], ["api", "120"], ["web", "80"]]
    assert caption["text"] == "last hour" and caption["isSubtle"] is True

    pie, bar, actions = els[10:]
    assert pie["title"] == "Share"
    assert pie["data"] == [{"legend": "a", "value": 3}]
    assert pie["fallback"]["type"] == "Table"
    assert bar["data"] == [
        {"legend": "req", "values": [{"x": "Mon", "y": 1}, {"x": "Tue", "y": 2.5}]}
    ]
    assert bar["xAxisTitle"] == "Day" and "yAxisTitle" not in bar
    assert [
        [cell["items"][0]["text"] for cell in row["cells"]]
        for row in bar["fallback"]["rows"]
    ] == [["Day", "req"], ["Mon", "1"], ["Tue", "2.5"]]

    go, stop, doc = actions["actions"]
    assert go == {
        "type": "Action.Execute",
        "title": "Go",
        "verb": CARD_BUTTON_VERB,
        "data": {"switchCard": {"action": "switch.ui:go", "value": "g"}},
        "fallback": "drop",
        "style": "positive",
    }
    assert stop["style"] == "destructive"
    assert stop["data"]["switchCard"]["value"] == "stop"
    assert doc == {
        "type": "Action.OpenUrl",
        "title": "Docs",
        "url": "https://example.com/docs",
    }


def test_line_and_area_charts_draw_as_line_charts() -> None:
    for kind in ("line", "area"):
        spec = _spec(
            {
                "c": _el(
                    "Chart",
                    title="t",
                    chart={
                        "type": kind,
                        "categories": ["a"],
                        "series": [{"name": "s", "values": [1]}],
                    },
                )
            },
            ["c"],
        )
        assert _elements(spec)[0]["type"] == "Chart.Line"


def test_code_in_a_card_text_is_drawn_as_written() -> None:
    """Card text is broken where it could mention anyone; code is drawn by
    elements that read no markup, so it goes as the author wrote it, and a
    Text's style is the prose's alone."""
    spec = _spec(
        {"t": _el("Text", content="Run <b>:\n```html\n<at>x</at>\n```", style="muted")},
        ["t"],
    )

    prose, code = _elements(spec)

    assert prose["text"] == "Run <\u200bb>:" and prose["isSubtle"] is True
    assert code["type"] == "CodeBlock"
    assert code["codeSnippet"] == "<at>x</at>"
    assert code["language"] == "HTML"
    assert "isSubtle" not in code


async def test_card_text_cannot_mention_anybody() -> None:
    adapter, connector = _teams()
    adapter.prime_mention_targets({"alice": "aad-alice"})
    spec = _spec(
        {"t": _el("Text", content="@alice <at>alice</at> @channel")},
        ["t"],
        title="hi @alice",
    )

    await adapter.send_ui_message(
        CHANNEL, AGENT, spec, "body", ROOT, room_wide_mention=False
    )

    card = _card(connector.sends[0]["activity"])
    assert "msteams" not in card
    texts = " ".join(e.get("text", "") for e in card["body"][1:])
    assert "<at>" not in texts
    assert "@channel" not in texts


async def test_the_card_replaces_the_body_and_the_body_is_the_preview() -> None:
    adapter, connector = _teams()

    ref = await adapter.send_ui_message(
        CHANNEL, AGENT, FULL, "All green", ROOT, room_wide_mention=False
    )

    assert ref == "MSG1"
    sent = connector.sends[0]
    assert sent["conversation_id"] == CONVERSATION
    activity = sent["activity"]
    assert activity["summary"].endswith(": All green")
    card = _card(activity)
    assert card["version"] == "1.5"
    assert card["fallbackText"].endswith(": All green")
    # The agent's header, then the card; the body is not drawn again.
    assert card["body"][0]["type"] == "ColumnSet"
    assert card["body"][1]["text"] == "Status"
    assert all(e.get("text") != "All green" for e in card["body"])


async def test_a_refused_card_raises_so_the_body_is_posted_instead() -> None:
    adapter, connector = _teams()
    connector.fail_send = BotConnectorRefused("too big", status=None, retry_after=None)

    with pytest.raises(CardRejectedError, match="too big"):
        await adapter.send_ui_message(
            CHANNEL, AGENT, FULL, "body", ROOT, room_wide_mention=False
        )


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        # The Bot Framework's ErrorResponse: {"error": {"code", "message"}}.
        (
            400,
            {"error": {"code": "BadArgument", "message": "Unknown element type"}},
            "BadArgument",
        ),
        (
            413,
            {"error": {"code": "MessageSizeTooBig", "message": "Too large"}},
            "MessageSizeTooBig",
        ),
        (400, "Bad Request", None),
    ],
)
async def test_a_card_teams_refuses_says_with_what_status_and_code(
    status: int, body: Any, code: str | None
) -> None:
    """From the connector's own answer, so the caller can say why the card
    was not shown."""

    def answer(request: httpx.Request) -> httpx.Response:
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    adapter, _ = _teams()
    adapter._connector = BotConnectorClient(
        tokens=_FakeTokens(),  # type: ignore[arg-type]
        http=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
        allowed_hosts=None,
        on_bot_disabled=lambda: None,
    )

    with pytest.raises(CardRefused) as refused:
        await adapter.send_ui_message(
            CHANNEL, AGENT, FULL, "body", ROOT, room_wide_mention=False
        )

    assert isinstance(refused.value, CardRejectedError)
    assert (refused.value.status, refused.value.code) == (status, code)
    assert str(refused.value) == (
        "the card is too large for a Teams message."
        if status == 413
        else f"Teams refused the card ({status}{f' {code}' if code else ''})."
    )


async def test_an_unknown_outcome_is_not_raised_so_nothing_posts_twice() -> None:
    adapter, connector = _teams()
    connector.fail_send = BotConnectorUnavailable(
        "timeout", status=None, retry_after=None
    )

    assert (
        await adapter.send_ui_message(
            CHANNEL, AGENT, FULL, "body", ROOT, room_wide_mention=False
        )
        is None
    )


def _press(action: str = "switch.ui:go", value: str = "g") -> dict[str, Any]:
    return {
        "type": "invoke",
        "name": "adaptiveCard/action",
        "serviceUrl": SERVICE_URL,
        "conversation": {"id": CONVERSATION, "conversationType": "channel"},
        "channelData": {"channel": {"id": CHANNEL}},
        "replyToId": "MSG1",
        "from": {"id": "29:presser", "aadObjectId": "aad-kim", "name": "kim"},
        "value": {
            "action": {
                "type": "Action.Execute",
                "verb": CARD_BUTTON_VERB,
                "data": {"switchCard": {"action": action, "value": value}},
            },
            "trigger": "manual",
        },
    }


def _handled() -> tuple[TeamsAdapter, _Connector, list[InboundInteraction]]:
    adapter, connector = _teams()
    seen: list[InboundInteraction] = []

    async def record(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(record)
    return adapter, connector, seen


async def test_a_press_names_the_card_by_the_ref_it_was_posted_under() -> None:
    adapter, _, seen = _handled()
    ref = await adapter.send_ui_message(
        CHANNEL, AGENT, BUTTONS, "pick", ROOT, room_wide_mention=False
    )

    assert await adapter.receive_activity(_press()) == PRESS_TAKEN

    [press] = seen
    assert press.action_id == "switch.ui:go"
    assert press.value == "g"
    assert press.message_ref == ref
    assert press.sender_id == "aad-kim"
    assert press.channel_id == CHANNEL


async def test_a_press_not_carrying_a_card_action_is_refused() -> None:
    adapter, _, seen = _handled()

    answer = await adapter.receive_activity(_press(action="other:go"))

    assert answer is not None and answer["statusCode"] == 400
    assert seen == []


@pytest.mark.parametrize(
    "conversation",
    [
        pytest.param(f"{CHANNEL};messageid=MSG1", id="its-own-post"),
        pytest.param(CONVERSATION, id="under-a-thread-root"),
    ],
)
async def test_a_settled_card_is_redrawn_with_who_chose_and_only_its_links(
    conversation: str,
) -> None:
    """Redrawn from the card as the room holds it, in the conversation the
    press came from, so it needs no record of the post and settles after a
    restart too."""
    spec = _spec(
        {
            "a1": _el("Actions", ["go", "docs"]),
            "go": _el("Button", id="go", label="Go", value="g"),
            "docs": _el("LinkButton", label="Docs", url="https://example.com/docs"),
            "a2": _el("Actions", ["no"]),
            "no": _el("Button", id="no", label="No"),
        },
        ["a1", "a2"],
        title="Pick",
    )
    adapter, connector = _teams()

    async def settle(interaction: InboundInteraction) -> None:
        await adapter.settle_card_press(
            interaction.model_copy(update={"sender_display_name": "@kim"}),
            "Go",
            author=AGENT,
            spec=spec,
            body="pick",
        )

    adapter.set_interaction_handler(settle)
    press = _press()
    press["conversation"]["id"] = conversation

    assert await adapter.receive_activity(press) == PRESS_TAKEN

    [update] = connector.updates
    assert update["activity_id"] == "MSG1"
    assert update["conversation_id"] == conversation
    assert update["service_url"] == SERVICE_URL
    assert update["activity"]["summary"].endswith(": pick")
    body = _card(update["activity"])["body"]
    assert [e["type"] for e in body[1:]] == ["TextBlock", "ActionSet", "TextBlock"]
    assert [a["type"] for a in body[2]["actions"]] == ["Action.OpenUrl"]
    assert body[3]["text"] == "✅ @​kim chose Go"


@pytest.mark.parametrize("n", [20000, 30000, 60000])
async def test_a_card_at_the_size_limit_still_fits_once_answered(n: int) -> None:
    """Fitted with room for the longest line naming who answered, so the
    redraw is never the activity Teams refuses."""
    label = "<" * 75
    texts = {
        f"t{i}": _el("Text", content="x" * min(3000, n - i)) for i in range(0, n, 3000)
    }
    spec = _spec(
        {
            **texts,
            "a": _el("Actions", ["go"]),
            "go": _el("Button", id="go", label=label, value="g"),
        },
        [*texts, "a"],
        title="Pick",
    )
    adapter, connector = _teams()

    await adapter.send_ui_message(
        CHANNEL, AGENT, spec, "pick", ROOT, room_wide_mention=False
    )
    await adapter.settle_card_press(
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id="aad-kim",
            sender_name="kim",
            sender_display_name=answerer_name("@" * 100),
            action_id="switch.ui:go",
            value="g",
            message_ref="MSG1",
        ),
        label,
        author=AGENT,
        spec=spec,
        body="pick",
    )

    [sent] = connector.sends
    [update] = connector.updates
    checked_payload("send", sent["activity"])
    checked_payload("update", update["activity"])


# ── Notices with buttons ─────────────────────────────────────────────────────

NOTICE = parse_ui_spec(notice_card("n-1"))
NOTICE_TEXT = "**helper** wants to change **builder**\n\nOnly @ada can approve"
TYPED = "ada can reply `!agent-change builder confirm` or `… drop` within 10 minutes."
EXPIRES = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)


async def _notice(adapter: TeamsAdapter) -> str | None:
    return await adapter.admin_card(
        CHANNEL, NOTICE_TEXT, NOTICE, ROOT, fallback=TYPED, expires_at=EXPIRES
    )


async def test_a_notices_code_spans_are_drawn_without_their_backticks() -> None:
    """A TextBlock has no inline code, so each value a request shows in one
    would arrive in backticks. It is drawn as its plain content instead, an
    `@name` in it defused so it mentions nobody; what a client that cannot
    draw the card shows is left as typed."""
    adapter, connector, _ = _handled()
    adapter.prime_mention_targets({"ada": "aad-ada"})

    await adapter.admin_card(
        CHANNEL,
        "**helper** wants to change **builder**\n\n"
        "- working folder `/srv/builds` (was: `/work/agents/builder`)\n"
        "- instructions `ask @ada first`",
        NOTICE,
        ROOT,
        fallback=TYPED,
        expires_at=EXPIRES,
    )

    [sent] = connector.sends
    card = _card(sent["activity"])
    changes = card["body"][1]
    assert changes["text"] == (
        "- working folder /srv/builds (was: /work/agents/builder)\n"
        "- instructions ask @\u200bada first"
    )
    assert "`" not in json.dumps(card["body"])
    assert "msteams" not in card
    assert card["fallbackText"] == adapter.translate_outbound(TYPED)


async def test_a_notice_with_buttons_is_a_card_in_the_bots_own_voice() -> None:
    """No agent header, its buttons pressable, the owner really mentioned,
    and when it expires in each reader's own time. A client that cannot draw
    the card shows what to type instead."""
    adapter, connector, _ = _handled()
    adapter.prime_mention_targets({"ada": "aad-ada"})

    ref = await _notice(adapter)

    assert ref == "MSG1"
    [sent] = connector.sends
    assert sent["conversation_id"] == CONVERSATION
    activity = sent["activity"]
    assert activity["summary"] == adapter.translate_outbound(NOTICE_TEXT)
    card = _card(activity)
    assert card["version"] == "1.5"
    assert card["fallbackText"] == adapter.translate_outbound(TYPED)
    heading, owner, expiry, buttons = card["body"]
    assert heading["text"] == "**helper** wants to change **builder**"
    assert owner["text"] == "Only <at>ada</at> can approve"
    assert expiry["text"] == "Expires at {{TIME(2027-01-15T08:00:00Z)}}"
    assert expiry["isSubtle"] is True
    assert [
        (a["type"], a["title"], a["verb"], a["data"]) for a in buttons["actions"]
    ] == [
        (
            "Action.Execute",
            "Approve",
            CARD_BUTTON_VERB,
            {"switchCard": {"action": "switch.ui:confirm", "value": "n-1"}},
        ),
        (
            "Action.Execute",
            "Drop",
            CARD_BUTTON_VERB,
            {"switchCard": {"action": "switch.ui:drop", "value": "n-1"}},
        ),
    ]
    assert card["msteams"]["entities"] == [
        {
            "type": "mention",
            "text": "<at>ada</at>",
            "mentioned": {"id": "aad-ada", "name": "ada"},
        }
    ]


async def test_a_notice_where_presses_go_nowhere_is_its_typed_text() -> None:
    adapter, connector = _teams()

    await _notice(adapter)

    [sent] = connector.sends
    assert sent["activity"] == {"type": "message", "text": TYPED}


class _RefusesCards(_Connector):
    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        if "attachments" in activity:
            raise BotConnectorRefused("bad card", status=400, retry_after=None)
        return await super().send_to_conversation(
            service_url=service_url,
            conversation_id=conversation_id,
            activity=activity,
        )


async def test_a_notice_whose_card_teams_refuses_is_its_typed_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, _, _ = _handled()
    connector = _RefusesCards()
    adapter._connector = connector  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING):
        await _notice(adapter)

    [sent] = connector.sends
    assert sent["activity"]["text"] == TYPED
    assert sent["conversation_id"] == CONVERSATION
    assert "Teams refused the buttons on a notice" in caplog.text


async def test_a_throttled_notice_is_waited_out_then_handed_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The text would be throttled too: past the wait, the notice is handed
    back to be posted later, never sent as text in its place."""
    waits: list[float] = []

    async def no_wait(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(teams_adapter.asyncio, "sleep", no_wait)
    adapter, connector, _ = _handled()
    connector.fail_send = BotConnectorThrottled("slow", status=429, retry_after=1.0)

    with pytest.raises(TeamsStillThrottled):
        await _notice(adapter)

    assert waits, "the rate limit was not waited out before handing it back"


async def test_a_notice_where_the_app_is_not_says_so_rather_than_posting_text() -> None:
    adapter, connector, _ = _handled()
    connector.fail_send = BotConnectorNotInConversation(
        "not in roster", status=403, retry_after=None
    )

    with pytest.raises(PlatformRefused) as refused:
        await _notice(adapter)

    assert refused.value.channel_reachable is False


async def test_updating_a_notice_to_how_it_ended_takes_its_buttons_off() -> None:
    adapter, connector, _ = _handled()
    ref = await _notice(adapter)
    assert ref is not None

    await adapter.update_admin_card(
        CHANNEL, ref, "asks\n\n✅ Approved by ada", None, None
    )

    [update] = connector.updates
    assert (update["activity_id"], update["conversation_id"]) == (ref, CONVERSATION)
    card = _card(update["activity"])
    assert [e["text"] for e in card["body"]] == ["asks", "✅ Approved by ada"]
    assert all(e["type"] == "TextBlock" for e in card["body"])
    assert card["version"] == "1.4"


async def test_updating_a_notice_draws_the_buttons_of_its_new_state() -> None:
    adapter, connector, _ = _handled()
    ref = await _notice(adapter)
    assert ref is not None

    await adapter.update_admin_card(
        CHANNEL, ref, "Expired", parse_ui_spec(again_card("n-1")), None
    )
    await adapter.update_admin_card(CHANNEL, ref, "Waiting", NOTICE, EXPIRES)

    expired, waiting = (_card(u["activity"])["body"] for u in connector.updates)
    assert [a["title"] for a in expired[-1]["actions"]] == ["Ask again"]
    assert [e["type"] for e in waiting] == ["TextBlock", "TextBlock", "ActionSet"]
    assert waiting[1]["text"] == "Expires at {{TIME(2027-01-15T08:00:00Z)}}"
    assert [a["title"] for a in waiting[2]["actions"]] == ["Approve", "Drop"]


async def test_a_notice_teams_will_not_update_stays_as_it_was(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The room has already been answered, so the update never raises."""
    adapter, connector, _ = _handled()
    ref = await _notice(adapter)
    assert ref is not None
    connector.fail_update = BotConnectorRefused("no", status=400, retry_after=None)

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, ref, "done", None, None)

    assert connector.updates == []
    assert "so it stays as it was" in caplog.text


def test_notices_draw_buttons_only_where_presses_go_somewhere() -> None:
    adapter, _ = _teams()
    assert adapter.draws_admin_cards() is False

    adapter, _, _ = _handled()
    assert adapter.draws_admin_cards() is True
