"""Switch Markdown as Signal text, mentions by ACI in UTF-16 units, and what
signal-cli's send answers mean."""

from __future__ import annotations

import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.bridges.collaboration.adapter import PlatformRefused
from switch_core.bridges.collaboration.signal.adapter import SignalAdapter
from switch_core.bridges.collaboration.signal.daemon import (
    SignalDaemonError,
    SignalDaemonUnavailable,
)
from switch_core.bridges.collaboration.signal.formatting import (
    MENTION_MARK,
    fit_utf16,
    mark_mentions,
    place_mentions,
    to_signal_text,
    utf16_len,
    write_mentions,
)
from switch_core.bridges.collaboration.signal.sends import (
    CAPTCHA_RETRY_AFTER,
    SignalRefused,
    SignalThrottled,
    read_send_result,
    redact_numbers,
    refusal_of,
)

ALICE = "aaaaaaaa-1111-4111-8111-111111111111"
BOB = "bbbbbbbb-2222-4222-8222-222222222222"


def test_styles_are_ranges_in_utf16_units() -> None:
    text, styles = to_signal_text("😀 **bold** and `code`")
    assert text == "😀 bold and code"
    assert styles == ["3:4:BOLD", "12:4:MONOSPACE"]


def test_mentions_go_out_as_start_length_aci_after_styling() -> None:
    marked, acis = mark_mentions(
        "**Hi** 🎉 @Alice_aaaaaaaa and @Bob_bbbbbbbb.",
        {
            "Alice_aaaaaaaa": ALICE,
            "Bob_bbbbbbbb": BOB,
        },
    )
    text, _ = to_signal_text(marked)
    assert text == f"Hi 🎉 {MENTION_MARK} and {MENTION_MARK}."
    assert place_mentions(text, acis) == [f"6:1:{ALICE}", f"12:1:{BOB}"]


def test_a_handle_inside_a_longer_word_is_not_a_mention() -> None:
    marked, acis = mark_mentions(
        "@Alice_aaaaaaaa2 and @Alice_aaaaaaaa", {"Alice_aaaaaaaa": ALICE}
    )
    assert acis == [ALICE]
    assert marked == f"@Alice_aaaaaaaa2 and {MENTION_MARK}"


def test_a_stray_mark_is_not_a_mention() -> None:
    marked, acis = mark_mentions(f"odd {MENTION_MARK}", {})
    assert MENTION_MARK not in marked and acis == []


def test_inbound_marks_are_written_as_names() -> None:
    text = f"👋 {MENTION_MARK} look"
    named = write_mentions(
        text, [{"start": 3, "length": 1, "uuid": ALICE}], lambda aci: "Alice"
    )
    assert named == "👋 @Alice look"


def test_fitting_counts_utf16_units() -> None:
    fitted = fit_utf16("😀" * 60, 100)
    assert utf16_len(fitted) <= 100
    assert fitted.endswith("…")
    assert fit_utf16("short", 100) == "short"


def test_numbers_are_redacted_from_signal_clis_words() -> None:
    assert "+15550100002" not in redact_numbers(
        "The user +15550100002 is not registered."
    )


def _error(code: int, message: str, *results: dict[str, object]) -> SignalDaemonError:
    data = {"response": {"timestamp": 5, "results": list(results)}} if results else None
    return SignalDaemonError(code, message, data)


def _result(kind: str, **extra: object) -> dict[str, object]:
    return {
        "recipientAddress": {"uuid": ALICE, "number": "+15550100002"},
        "type": kind,
        **extra,
    }


def test_an_unregistered_recipient_is_permanent() -> None:
    refusal = refusal_of(
        _error(-1, "Failed to send message", _result("UNREGISTERED_FAILURE")),
        group=False,
        what="x",
    )
    assert isinstance(refusal, SignalRefused)
    assert SignalAdapter.classify_refusal(refusal) == "permanent"
    assert not refusal.channel_reachable
    assert "+1555" not in str(refusal)


def test_a_rate_limit_waits_as_long_as_signal_says() -> None:
    refusal = refusal_of(
        _error(
            -5, "rate limited", _result("RATE_LIMIT_FAILURE", retryAfterSeconds=120)
        ),
        group=False,
        what="x",
    )
    assert isinstance(refusal, SignalThrottled)
    assert refusal.retry_after == 120
    assert refusal.captcha_token is None
    assert SignalAdapter.classify_refusal(refusal) == "transient"


def test_a_captcha_is_a_rate_limit_with_a_token() -> None:
    refusal = refusal_of(
        _error(
            -5, "rate limited", _result("RATE_LIMIT_FAILURE", token="challenge-token")
        ),
        group=False,
        what="x",
    )
    assert isinstance(refusal, SignalThrottled)
    assert refusal.captcha_token == "challenge-token"


@pytest.mark.parametrize(
    "kind", ["NETWORK_FAILURE", "INVALID_PRE_KEY_FAILURE", "IDENTITY_FAILURE"]
)
def test_failures_on_the_way_are_waited_out(kind: str) -> None:
    code = -4 if kind == "IDENTITY_FAILURE" else -1
    refusal = refusal_of(
        _error(code, "Failed to send message", _result(kind)), group=False, what="x"
    )
    assert isinstance(refusal, SignalThrottled)


@pytest.mark.parametrize(
    "message",
    ["User is not a member in group: Team (abc=)", "Group not found: abc="],
)
def test_a_group_the_account_is_out_of_is_gone_for_certain(message: str) -> None:
    refusal = refusal_of(_error(-1, message), group=True, what="x")
    assert isinstance(refusal, SignalRefused)
    wrapped = RuntimeError("relay failed")
    wrapped.__cause__ = refusal
    assert SignalAdapter.refused_as_gone(wrapped)
    assert SignalAdapter.gone_for_certain(wrapped)
    assert SignalAdapter.classify_refusal(wrapped) == "permanent"


def test_an_announcement_only_group_is_bounded_and_says_why() -> None:
    refusal = refusal_of(
        _error(-1, "User is not allowed to send message to group: Team (abc=)"),
        group=True,
        what="x",
    )
    assert isinstance(refusal, PlatformRefused)
    assert "admins" in refusal.reason
    assert SignalAdapter.classify_refusal(refusal) == "bounded"
    assert not SignalAdapter.refused_as_gone(refusal)


def test_an_unknown_account_is_left_as_the_error() -> None:
    error = SignalDaemonError(-32602, "Specified account does not exist", None)
    assert refusal_of(error, group=False, what="x") is error


def test_send_results_are_read_without_numbers() -> None:
    sent = read_send_result(
        {
            "timestamp": 9,
            "results": [
                _result("SUCCESS"),
                {**_result("UNREGISTERED_FAILURE"), "recipientAddress": {"uuid": BOB}},
            ],
        }
    )
    assert sent.timestamp == 9
    assert [(r.aci, r.ok) for r in sent.results] == [(ALICE, True), (BOB, False)]
    assert "+1555" not in repr(sent)


def test_styles_nest() -> None:
    assert to_signal_text("**a *b* c**") == ("a b c", ["0:5:BOLD", "2:1:ITALIC"])
    assert to_signal_text("*a **b** c*") == ("a b c", ["0:5:ITALIC", "2:1:BOLD"])
    assert to_signal_text("**see `x` now**") == (
        "see x now",
        ["0:9:BOLD", "4:1:MONOSPACE"],
    )


@pytest.mark.parametrize(
    "markdown",
    [
        "see https://github.com/org/_private_/repo now",
        "see https://example.com/*a*/b now",
        "foo__bar__baz and snake_case_name",
    ],
)
def test_addresses_and_words_keep_their_underscores_and_stars(markdown: str) -> None:
    assert to_signal_text(markdown) == (markdown, [])


def test_a_link_keeps_its_address_and_styles_around_it_still_apply() -> None:
    assert to_signal_text("[docs](https://x.example/_a_) ok") == (
        "docs (https://x.example/_a_) ok",
        [],
    )
    assert to_signal_text("**see https://x.example/_a_**") == (
        "see https://x.example/_a_",
        ["0:25:BOLD"],
    )


def test_a_long_heavily_styled_reply_is_styled_in_one_go() -> None:
    reply = "".join(f"x `p{i}` " for i in range(3500))[:27_000]
    started = time.perf_counter()
    text, styles = to_signal_text(reply)
    assert time.perf_counter() - started < 0.5
    assert len(styles) > 2500
    assert "`" not in text


@given(st.text(alphabet="*_~`ab \n😀h:/.", max_size=60))
def test_styling_only_takes_markers_out_and_ranges_stay_inside(markdown: str) -> None:
    text, styles = to_signal_text(markdown)
    rest = iter(markdown)
    assert all(char in rest for char in text)
    total = utf16_len(text)
    for style in styles:
        start, length, _ = style.split(":")
        assert 0 <= int(start) and int(start) + int(length) <= total


def test_a_file_signal_cli_cannot_read_is_refused_for_good() -> None:
    refusal = refusal_of(
        SignalDaemonError(
            -32603,
            "Failed to send message: inline attachment #1: Invalid data URI "
            "(AttachmentInvalidException) (UnexpectedErrorException)",
            None,
        ),
        group=False,
        what="a message",
    )
    assert isinstance(refusal, SignalRefused)
    assert refusal.channel_reachable
    assert SignalAdapter.classify_refusal(refusal) == "permanent"


def test_a_failed_upload_is_not_a_refusal() -> None:
    error = SignalDaemonError(
        -32603,
        "Failed to send message: inline attachment #1: Connection reset "
        "(AttachmentInvalidException) (UnexpectedErrorException)",
        None,
    )
    assert refusal_of(error, group=False, what="a message") is error


@pytest.mark.parametrize("status", [502, 503])
def test_signal_cli_down_behind_its_proxy_is_waited_out(status: int) -> None:
    refusal = refusal_of(
        SignalDaemonUnavailable(status, "down", None), group=False, what="x"
    )
    assert isinstance(refusal, SignalThrottled)
    assert SignalAdapter.classify_refusal(refusal) == "transient"


def test_a_captcha_is_tried_again_soon_whatever_wait_signal_names() -> None:
    refusal = refusal_of(
        _error(
            -5,
            "rate limited",
            _result("RATE_LIMIT_FAILURE", token="challenge", retryAfterSeconds=86_400),
        ),
        group=False,
        what="x",
    )
    assert isinstance(refusal, SignalThrottled)
    assert refusal.retry_after == CAPTCHA_RETRY_AFTER == 300
    plain = refusal_of(
        _error(
            -5, "rate limited", _result("RATE_LIMIT_FAILURE", retryAfterSeconds=86_400)
        ),
        group=False,
        what="x",
    )
    assert isinstance(plain, SignalThrottled)
    assert plain.retry_after == 86_400
