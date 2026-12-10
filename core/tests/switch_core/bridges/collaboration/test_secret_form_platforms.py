"""The secret form on Slack and Discord: Answer opens a native modal as the
press's own response, the modal shows the request with its warning and the
platform's input limit, and a submission comes back with the value held as a
`SecretStr`."""

from __future__ import annotations

import json
from typing import Any

import discord
from slack_sdk.socket_mode.request import SocketModeRequest

from switch_core.bridges.collaboration.discord.adapter import (
    SECRET_FORM_PREFIX,
    submitted_fields,
)
from switch_core.bridges.collaboration.discord.ui_embeds import card_custom_id
from switch_core.bridges.collaboration.models import (
    InboundInteraction,
    InboundSecretAnswer,
    SecretForm,
)
from switch_core.bridges.collaboration.slack.adapter import (
    SECRET_FORM_CALLBACK,
    secret_form_view,
)
from switch_core.management.agent_secret_forms import ANSWER_ACTION

from .test_discord_card_buttons import _answering, _Interaction, _message
from .test_slack_ui_cards import _adapter as _slack_adapter
from .test_slack_ui_cards import _named, _run, _Socket

VALUE = "example-modal-secret-value"
FORM = SecretForm(
    request_id="req-1",
    agent_name="builder",
    name="EXAMPLE_API_KEY",
    purpose="to call the example API",
    warning="Typing it here sends it through Slack and Switch's server before it is sealed.",
    console_url="https://switch.example.test/deeplink/open/agent/a-1",
    consent=[
        "builder's model can read this value and could leak it.",
        "Others who can address builder can ask it to use the secret.",
        "An expiry only stops Switch delivering it. It does not revoke the key at its vendor.",
    ],
)


def _answer_press(trigger_id: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "trigger_id": trigger_id,
        "user": {"id": "U1", "username": "ada", "name": "ada"},
        "channel": {"id": "C1"},
        "container": {"type": "message", "channel_id": "C1", "message_ts": "1.0"},
        "message": {"ts": "1.0", "text": "asked", "blocks": []},
        "actions": [{"type": "button", "action_id": ANSWER_ACTION, "value": "req-1"}],
    }


def _slack_submission(delivery: str) -> dict[str, Any]:
    view = secret_form_view(FORM, "C1", "C1:0.5")
    return {
        "type": "view_submission",
        "user": {"id": "U1"},
        "view": {
            **view,
            "state": {
                "values": {
                    "delivery": {"delivery": {"selected_option": {"value": delivery}}},
                    "value": {"value": {"value": VALUE}},
                }
            },
        },
    }


class TestSlack:
    def test_the_modal_shows_the_request_its_warning_and_its_limit(self) -> None:
        view = secret_form_view(FORM, "C1", None)
        text = json.dumps(view["blocks"])

        assert view["callback_id"] == SECRET_FORM_CALLBACK
        assert "EXAMPLE_API_KEY" in text and "to call the example API" in text
        assert "through Slack and Switch" in text
        for line in FORM.consent:
            assert line in text
        assert all(
            len(b["text"]["text"]) <= 3000 for b in view["blocks"] if "text" in b
        )
        assert "<https://switch.example.test/deeplink/open/agent/a-1|" in text
        value = next(b for b in view["blocks"] if b.get("block_id") == "value")
        assert value["element"]["max_length"] == 3000
        assert "Switch Console" in value["hint"]["text"]
        delivery = next(b for b in view["blocks"] if b.get("block_id") == "delivery")
        assert [o["value"] for o in delivery["element"]["options"]] == ["env", "file"]

    def test_answer_opens_the_modal_with_the_press_trigger(self) -> None:
        adapter, client = _slack_adapter()
        adapter._resolve_user_name = _named("ada", "Ada")  # type: ignore[method-assign]
        opened: list[dict[str, Any]] = []

        async def views_open(**kwargs: Any) -> dict[str, Any]:
            opened.append(kwargs)
            return {"ok": True}

        client.views_open = views_open  # type: ignore[attr-defined]

        async def on_press(interaction: InboundInteraction) -> None:
            assert interaction.action_id == ANSWER_ACTION
            await adapter.open_secret_form(interaction, FORM)

        adapter.set_interaction_handler(on_press)
        _run(
            adapter._handle_socket_event(
                _Socket(),  # type: ignore[arg-type]
                SocketModeRequest(
                    type="interactive", envelope_id="e1", payload=_answer_press("T-9")
                ),
            )
        )

        [call] = opened
        assert call["trigger_id"] == "T-9"
        assert json.loads(call["view"]["private_metadata"]) == {
            "request_id": "req-1",
            "channel_id": "C1",
            "thread_ref": None,
        }

    def test_a_submission_arrives_with_the_value_hidden(self) -> None:
        adapter, _client = _slack_adapter()
        adapter._resolve_user_name = _named("ada", "Ada")  # type: ignore[method-assign]
        seen: list[InboundSecretAnswer] = []

        async def on_answer(answer: InboundSecretAnswer) -> None:
            seen.append(answer)

        adapter.set_secret_answer_handler(on_answer)
        _run(
            adapter._handle_socket_event(
                _Socket(),  # type: ignore[arg-type]
                SocketModeRequest(
                    type="interactive",
                    envelope_id="e2",
                    payload=_slack_submission("file"),
                ),
            )
        )

        [answer] = seen
        assert (answer.channel_id, answer.thread_ref, answer.sender_id) == (
            "C1",
            "C1:0.5",
            "U1",
        )
        assert (answer.request_id, answer.delivery) == ("req-1", "file")
        assert answer.value.get_secret_value() == VALUE
        assert VALUE not in repr(answer)


class TestDiscord:
    async def test_answer_is_not_deferred_and_opens_the_modal(self) -> None:
        adapter, _channel, thread, _webhook, _seen = _answering()

        async def on_press(interaction: InboundInteraction) -> None:
            await adapter.open_secret_form(interaction, FORM)

        adapter.set_interaction_handler(on_press)
        press = _Interaction(
            card_custom_id(ANSWER_ACTION, "req-1"),
            channel=thread,
            message=_message(thread),
        )

        await adapter._handle_interaction(press)  # type: ignore[arg-type]

        assert press.response.deferred == 0
        [modal] = press.response.modals
        payload = modal.to_dict()
        assert payload["custom_id"] == f"{SECRET_FORM_PREFIX}req-1"
        text = json.dumps(payload["components"])
        assert "EXAMPLE_API_KEY" in text and "to call the example API" in text
        assert "through Slack and Switch" in text
        for line in FORM.consent:
            assert discord.utils.escape_markdown(line) in text
        assert "(https://switch.example.test/deeplink/open/agent/a-1)" in text
        [value] = [
            c["component"]
            for c in payload["components"]
            if c.get("component", {}).get("custom_id") == "value"
        ]
        assert value["max_length"] == 4000

    async def test_a_refused_answer_is_the_press_private_reply(self) -> None:
        adapter, _channel, thread, _webhook, _seen = _answering()

        async def on_press(interaction: InboundInteraction) -> None:
            await adapter.tell_actor(
                interaction.channel_id, interaction.sender_id, "kim", None, "No."
            )

        adapter.set_interaction_handler(on_press)
        press = _Interaction(
            card_custom_id(ANSWER_ACTION, "req-1"),
            channel=thread,
            message=_message(thread),
        )

        await adapter._handle_interaction(press)  # type: ignore[arg-type]

        assert press.response.sent == [{"content": "No.", "ephemeral": True}]
        assert press.response.modals == []

    async def test_a_submission_arrives_with_the_value_hidden_and_is_answered(
        self,
    ) -> None:
        adapter, channel, thread, _webhook, _seen = _answering()
        seen: list[InboundSecretAnswer] = []

        async def on_answer(answer: InboundSecretAnswer) -> None:
            seen.append(answer)
            await adapter.tell_actor(
                answer.channel_id, answer.sender_id, "", None, "Gave it."
            )

        adapter.set_secret_answer_handler(on_answer)
        submit = _Interaction(
            f"{SECRET_FORM_PREFIX}req-1",
            channel=thread,
            message=None,
            kind=discord.InteractionType.modal_submit,
        )
        submit.data["components"] = [
            {"type": 10, "id": 1},
            {
                "type": 18,
                "component": {"type": 3, "custom_id": "delivery", "values": ["env"]},
            },
            {
                "type": 18,
                "component": {"type": 4, "custom_id": "value", "value": VALUE},
            },
        ]

        await adapter._handle_interaction(submit)  # type: ignore[arg-type]

        [answer] = seen
        assert answer.channel_id == str(channel.id)
        assert (answer.request_id, answer.delivery) == ("req-1", "env")
        assert answer.value.get_secret_value() == VALUE
        assert VALUE not in repr(answer)
        assert submit.response.deferred == 1
        assert submit.followup.sent == [{"content": "Gave it.", "ephemeral": True}]

    def test_submitted_fields_unwrap_labels_and_rows(self) -> None:
        assert submitted_fields(
            [
                {"type": 1, "components": [{"custom_id": "a", "value": "x"}]},
                {"type": 18, "component": {"custom_id": "b", "values": ["y"]}},
            ]
        ) == {"a": "x", "b": "y"}
