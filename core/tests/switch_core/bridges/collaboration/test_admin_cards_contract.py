"""Shared admin-notice card contract across Mattermost and Telegram.

Both adapters post an admin notice with interactive buttons, fall back to plain
typed text when the notice exceeds the single-post budget or the platform
refuses the buttons, avoid retrying on ambiguous timeouts, route every press on
an agent-change notice back to its button via `pressed_button`, redraw buttons
on state updates, strip buttons when settled (`spec=None`), log without
raising when an update is refused, and keep the buttons on a notice showing
the longest instructions diff a request shows.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from mattermostdriver.exceptions import InvalidOrMissingParameters
from telegram.error import BadRequest, ChatMigrated, Forbidden, TimedOut

from switch_core.bridges.agent.agent_change_requests import (
    _change_pairs,
    _serialize_managed_changes,
    again_card,
    capture_before,
    notice_card,
    typed_text,
    waiting_text,
)
from switch_core.bridges.agent.protocol.agent_management import ManagedAgentChanges
from switch_core.bridges.collaboration.telegram.chunking import MAX_MESSAGE
from switch_core.clients.agent_admin import ChangeRequest
from switch_core.ui_spec import parse_ui_spec, pressed_button

from . import (
    test_mattermost_admin_cards as mm_ac,
)
from . import (
    test_telegram_admin_cards as tg_ac,
)
from .test_mattermost_press import CHANNEL as MM_CHANNEL
from .test_mattermost_press import _record as _mm_record
from .test_mattermost_sdk_only import _posts as _mm_posts
from .test_telegram_adapter import _bot as _tg_bot


@dataclass
class AdminCardHarness:
    platform: str
    post_overlong: Callable[[], Awaitable[tuple[str | None, str, str, bool]]]
    post_with_refused_buttons: Callable[
        [pytest.LogCaptureFixture], Awaitable[list[tuple[str | None, str, str, bool]]]
    ]
    post_with_timeout: Callable[[], Awaitable[tuple[str | None, int]]]
    post_and_press_all_agent_change: Callable[
        [], Awaitable[tuple[str, list[str | None]]]
    ]
    update_with_new_spec: Callable[[], Awaitable[tuple[list[str], list[str]]]]
    update_without_spec: Callable[[], Awaitable[tuple[str, bool]]]
    update_with_refusal: Callable[[pytest.LogCaptureFixture], Awaitable[int]]


def _mattermost_harness() -> AdminCardHarness:
    async def post_overlong() -> tuple[str | None, str, str, bool]:
        adapter = mm_ac._adapter()
        _mm_record(adapter)
        mm_ac._channel(adapter)
        adapter._max_post_size = 4000
        long_notice = "\n".join(["A line of the notice."] * 300)
        ref = await mm_ac._post(adapter, content=long_notice)
        [post] = _mm_posts(adapter).created
        expected = adapter.translate_outbound(mm_ac.TYPED)
        return ref, str(post["message"]), expected, "props" in post

    async def post_with_refused_buttons(
        caplog: pytest.LogCaptureFixture,
    ) -> list[tuple[str | None, str, str, bool]]:
        adapter = mm_ac._adapter()
        _mm_record(adapter)
        mm_ac._channel(adapter)
        posts = _mm_posts(adapter)
        accept = posts.create_post
        tried: list[dict[str, Any]] = []

        def refuse_buttons(post: dict[str, Any]) -> dict[str, str]:
            tried.append(post)
            if "props" in post:
                raise InvalidOrMissingParameters("400 invalid action")
            return accept(post)

        posts.create_post = refuse_buttons  # type: ignore[method-assign]
        caplog.clear()
        ref = await mm_ac._post(adapter)
        assert [("props" in post) for post in tried] == [True, False]
        assert tried[1]["root_id"] == "root-1"
        assert "refused the buttons" in caplog.text
        expected = adapter.translate_outbound(mm_ac.TYPED)
        return [(ref, str(tried[1]["message"]), expected, "props" in tried[1])]

    async def post_with_timeout() -> tuple[str | None, int]:
        adapter = mm_ac._adapter()
        _mm_record(adapter)
        mm_ac._channel(adapter)
        posts = _mm_posts(adapter)
        posts.create_error = TimeoutError("response lost")
        ref = await mm_ac._post(adapter)
        assert posts.created_by == ["admin-bot"]
        return ref, len(posts.created)

    async def post_and_press_all_agent_change() -> tuple[str, list[str | None]]:
        adapter = mm_ac._adapter()
        seen = _mm_record(adapter)
        mm_ac._channel(adapter)
        spec = parse_ui_spec(notice_card("nonce-1"))
        ref = await mm_ac._post(adapter, spec)
        assert ref is not None
        for action in mm_ac._actions(_mm_posts(adapter).created[0]):
            await adapter._handle_callback(mm_ac._body_for(action, ref))
        pressed = [pressed_button(spec, p.action_id, p.value) for p in seen]
        assert {p.message_ref for p in seen} == {ref}
        return ref, [b.label if b else None for b in pressed]

    async def update_with_new_spec() -> tuple[list[str], list[str]]:
        adapter = mm_ac._adapter()
        seen = _mm_record(adapter)
        mm_ac._channel(adapter)
        ref = await mm_ac._post(adapter)
        assert ref is not None
        posts = _mm_posts(adapter)
        mm_ac._strip_integrations(posts, ref)
        again = parse_ui_spec(again_card("nonce-1"))
        await adapter.update_admin_card(MM_CHANNEL, ref, "**Expired**", again, None)
        patched_ref, patch = posts.patched[-1]
        assert patched_ref == ref
        assert patch["message"] == adapter.translate_outbound("**Expired**")
        assert patch["props"]["from_bot"] == "true"
        [attachment] = patch["props"]["attachments"]
        assert set(attachment) == {"actions"}
        [ask] = attachment["actions"]
        assert ask["id"] == "switchui0"
        await adapter._handle_callback(mm_ac._body_for(ask, ref))
        assert [(p.action_id, p.value) for p in seen] == [
            ("switch.ui:again", "nonce-1")
        ]
        first_labels = [str(ask["name"])]

        await adapter.update_admin_card(
            MM_CHANNEL, ref, "Waiting", mm_ac.NOTICE, mm_ac.EXPIRES
        )
        patched_ref, patch = posts.patched[-1]
        assert patched_ref == ref
        waiting = patch["props"]["attachments"]
        assert waiting[0]["footer"] == "Expires at 08:00 UTC"
        second_labels = [str(a["name"]) for a in waiting[0]["actions"]]
        return first_labels, second_labels

    async def update_without_spec() -> tuple[str, bool]:
        adapter = mm_ac._adapter()
        _mm_record(adapter)
        mm_ac._channel(adapter)
        ref = await mm_ac._post(adapter)
        assert ref is not None
        await adapter.update_admin_card(
            MM_CHANNEL, ref, "✅ Approved by ada", None, None
        )
        _ref, patch = _mm_posts(adapter).patched[-1]
        assert patch["props"]["from_bot"] == "true"
        return str(patch["message"]), "attachments" in patch["props"]

    async def update_with_refusal(caplog: pytest.LogCaptureFixture) -> int:
        adapter = mm_ac._adapter()
        _mm_record(adapter)
        mm_ac._channel(adapter)
        ref = await mm_ac._post(adapter)
        assert ref is not None
        posts = _mm_posts(adapter)
        posts.patch_error = InvalidOrMissingParameters("400 no")
        caplog.clear()
        await adapter.update_admin_card(MM_CHANNEL, ref, "Expired", None, None)
        assert "stays as it was" in caplog.text
        return len(posts.patched)

    return AdminCardHarness(
        platform="mattermost",
        post_overlong=post_overlong,
        post_with_refused_buttons=post_with_refused_buttons,
        post_with_timeout=post_with_timeout,
        post_and_press_all_agent_change=post_and_press_all_agent_change,
        update_with_new_spec=update_with_new_spec,
        update_without_spec=update_without_spec,
        update_with_refusal=update_with_refusal,
    )


def _telegram_harness() -> AdminCardHarness:
    async def post_overlong() -> tuple[str | None, str, str, bool]:
        adapter = tg_ac._adapter()
        tg_ac._handled(adapter)
        ref = await tg_ac._notice(adapter, content="x" * MAX_MESSAGE)
        [sent] = _tg_bot(adapter).messages
        expected = adapter.translate_outbound(tg_ac.TYPED)
        return ref, str(sent["text"]), expected, "reply_markup" in sent

    async def post_with_refused_buttons(
        caplog: pytest.LogCaptureFixture,
    ) -> list[tuple[str | None, str, str, bool]]:
        results: list[tuple[str | None, str, str, bool]] = []
        for refusal in (
            BadRequest("can't parse entities"),
            Forbidden("bot was kicked"),
            ChatMigrated(-1009876543210),
        ):
            adapter = tg_ac._adapter()
            tg_ac._handled(adapter)
            _tg_bot(adapter).send_message_error = refusal
            caplog.clear()
            ref = await tg_ac._notice(adapter)
            [sent] = _tg_bot(adapter).messages
            assert ref == f"{tg_ac.CHAT_ID}:501"
            assert "refused a notice with buttons" in caplog.text
            expected = adapter.translate_outbound(tg_ac.TYPED)
            results.append((ref, str(sent["text"]), expected, "reply_markup" in sent))
        return results

    async def post_with_timeout() -> tuple[str | None, int]:
        adapter = tg_ac._adapter()
        tg_ac._handled(adapter)
        _tg_bot(adapter).send_message_error = TimedOut()
        ref = await tg_ac._notice(adapter)
        return ref, len(_tg_bot(adapter).messages)

    async def post_and_press_all_agent_change() -> tuple[str, list[str | None]]:
        spec = parse_ui_spec(notice_card("nonce-1"))
        adapter = tg_ac._adapter()
        tg_ac._handled(adapter)
        ref = await tg_ac._notice(adapter, spec)
        assert ref is not None
        [row] = tg_ac._keyboard(_tg_bot(adapter).messages[0])
        labels: list[str | None] = []
        for drawn in row:
            [press] = await tg_ac._press(
                adapter, drawn.callback_data, **tg_ac._press_on(ref)
            )
            button = pressed_button(spec, press.action_id, press.value)
            assert button is not None and button.label == drawn.text
            labels.append(button.label)
        return ref, labels

    async def update_with_new_spec() -> tuple[list[str], list[str]]:
        poster = tg_ac._adapter()
        tg_ac._handled(poster)
        ref = await tg_ac._notice(poster)
        assert ref is not None
        message_id = int(ref.split(":")[1])
        adapter = tg_ac._adapter()
        await adapter.update_admin_card(
            tg_ac.CHANNEL, ref, "**Expired**", parse_ui_spec(again_card("n-1")), None
        )
        await adapter.update_admin_card(
            tg_ac.CHANNEL, ref, "Waiting", tg_ac.NOTICE, tg_ac.EXPIRES
        )
        expired, waiting = _tg_bot(adapter).edits
        for edit in (expired, waiting):
            assert edit["chat_id"] == tg_ac.CHAT_ID
            assert edit["message_id"] == message_id
            assert edit["parse_mode"] == "HTML"
        assert expired["text"] == "<b>Expired</b>"
        assert waiting["text"] == "Waiting" + tg_ac.EXPIRY_MARK
        expired_buttons = [b for r in tg_ac._keyboard(expired) for b in r]
        waiting_buttons = [b for r in tg_ac._keyboard(waiting) for b in r]
        assert [b.callback_data for b in expired_buttons] == ["sa:again n-1"]
        assert [b.callback_data for b in waiting_buttons] == [
            "sa:confirm n-1",
            "sa:drop n-1",
        ]
        return [b.text for b in expired_buttons], [b.text for b in waiting_buttons]

    async def update_without_spec() -> tuple[str, bool]:
        adapter = tg_ac._adapter()
        await adapter.update_admin_card(
            tg_ac.CHANNEL,
            f"{tg_ac.CHAT_ID}:501",
            "asks\n\n✅ Approved by **ada**",
            None,
            None,
        )
        [edit] = _tg_bot(adapter).edits
        return str(edit["text"]), edit["reply_markup"] is not None

    async def update_with_refusal(caplog: pytest.LogCaptureFixture) -> int:
        edits_total = 0
        for refusal in (
            BadRequest("message to edit not found"),
            Forbidden("bot was kicked"),
            TimedOut(),
        ):
            adapter = tg_ac._adapter()
            _tg_bot(adapter).edit_error = refusal
            caplog.clear()
            await adapter.update_admin_card(
                tg_ac.CHANNEL, f"{tg_ac.CHAT_ID}:501", "Done", None, None
            )
            assert "stays as it was" in caplog.text
            edits_total += len(_tg_bot(adapter).edits)
        return edits_total

    return AdminCardHarness(
        platform="telegram",
        post_overlong=post_overlong,
        post_with_refused_buttons=post_with_refused_buttons,
        post_with_timeout=post_with_timeout,
        post_and_press_all_agent_change=post_and_press_all_agent_change,
        update_with_new_spec=update_with_new_spec,
        update_without_spec=update_without_spec,
        update_with_refusal=update_with_refusal,
    )


_FACTORIES: dict[str, Callable[[], AdminCardHarness]] = {
    "mattermost": _mattermost_harness,
    "telegram": _telegram_harness,
}
_PLATFORMS = pytest.mark.parametrize("platform", ["mattermost", "telegram"])


@_PLATFORMS
async def test_overlong_notice_falls_back_to_typed_text(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _FACTORIES[platform]()

    with caplog.at_level(logging.WARNING):
        ref, text, expected_text, has_buttons = await harness.post_overlong()

    assert ref is not None
    assert text == expected_text
    assert has_buttons is False
    assert "without its buttons" in caplog.text


@_PLATFORMS
async def test_refused_buttons_post_falls_back_to_typed_text(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _FACTORIES[platform]()

    with caplog.at_level(logging.WARNING):
        results = await harness.post_with_refused_buttons(caplog)

    assert results
    for ref, text, expected_text, has_buttons in results:
        assert ref is not None
        assert text == expected_text
        assert has_buttons is False


@_PLATFORMS
async def test_timeout_on_post_does_not_retry_and_returns_none(platform: str) -> None:
    harness = _FACTORIES[platform]()

    ref, posted_count = await harness.post_with_timeout()

    assert ref is None
    assert posted_count == 0


@_PLATFORMS
async def test_every_button_on_agent_change_card_resolves_to_its_button(
    platform: str,
) -> None:
    harness = _FACTORIES[platform]()

    ref, labels = await harness.post_and_press_all_agent_change()

    assert ref
    assert labels == ["Approve", "Drop"]


@_PLATFORMS
async def test_updating_notice_draws_buttons_of_new_state(platform: str) -> None:
    harness = _FACTORIES[platform]()

    first_labels, second_labels = await harness.update_with_new_spec()

    assert first_labels == ["Ask again"]
    assert second_labels == ["Approve", "Drop"]


@_PLATFORMS
async def test_updating_notice_without_spec_strips_buttons(platform: str) -> None:
    harness = _FACTORIES[platform]()

    text, has_buttons = await harness.update_without_spec()

    assert "Approved by" in text
    assert has_buttons is False


@_PLATFORMS
async def test_refused_update_logs_and_does_not_raise(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _FACTORIES[platform]()

    with caplog.at_level(logging.WARNING):
        edits = await harness.update_with_refusal(caplog)

    assert edits == 0


def _instructions_rewritten() -> ChangeRequest:
    """A waiting request that rewrites every line of long instructions, each
    line far over what a request shows of it: the longest diff a notice
    shows (`_instructions_diff`)."""
    changes = ManagedAgentChanges(
        provider=None,
        model=None,
        advanced_config=None,
        instructions="\n".join(f"new rule {n}: " + "y" * 400 for n in range(300)),
        auto_mode=None,
        auto_approve=None,
        directory=None,
        isolation=None,
        machine=None,
        desired_state=None,
    )
    was = "\n".join(f"old rule {n}: " + "x" * 400 for n in range(300))
    return ChangeRequest(
        requested_by_id="helper-id",
        requested_by="helper",
        requested_by_label="helper",
        owner_id="ada-id",
        owner_name="ada",
        agent_name="builder",
        agent_id="builder-id",
        asks_to="change **builder**",
        fields=("instructions",),
        summary=tuple(line for _f, line in _change_pairs(changes, None)),
        before=capture_before(changes, {"instructions": was}, None, None),
        apply=None,
        action={
            "kind": "agent_change",
            "tenant_id": "t-1",
            "agent_id": "builder-id",
            "changes": _serialize_managed_changes(changes),
            "addressing": None,
        },
    )


@_PLATFORMS
async def test_a_notice_showing_an_instructions_diff_keeps_its_buttons(
    platform: str,
) -> None:
    """The capped diff keeps the waiting notice within each platform's single
    post, so it is drawn with its Approve and Drop buttons, not as text."""
    request = _instructions_rewritten()
    text = waiting_text(request, "@ada")
    typed = typed_text(request, "@ada")
    assert "and 595 more" in text
    if platform == "mattermost":
        adapter = mm_ac._adapter()
        _mm_record(adapter)
        mm_ac._channel(adapter)
        # The smallest post Mattermost allows.
        adapter._max_post_size = 4000
        ref = await adapter.admin_card(
            MM_CHANNEL, text, mm_ac.NOTICE, None, fallback=typed, expires_at=None
        )
        [post] = _mm_posts(adapter).created
        assert ref is not None
        assert post["message"] == adapter.translate_outbound(text)
        assert mm_ac._actions(post)
    else:
        adapter = tg_ac._adapter()
        tg_ac._handled(adapter)
        ref = await adapter.admin_card(
            tg_ac.CHANNEL, text, tg_ac.NOTICE, None, fallback=typed, expires_at=None
        )
        [sent] = _tg_bot(adapter).messages
        assert ref is not None
        assert tg_ac._keyboard(sent)
