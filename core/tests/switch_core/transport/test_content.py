"""Tests for switch_core.transport.content formatting and sanitization."""

from __future__ import annotations

import pytest

from switch_core.transport.content import (
    _rendered,
    edited_content,
    media_content,
    message_content,
    thread_relation,
)


def test_thread_relation() -> None:
    assert thread_relation("$event123") == {
        "rel_type": "m.thread",
        "event_id": "$event123",
    }


def test_message_content_plain_text() -> None:
    msg = message_content("hello world", sender_name="alice")
    assert msg == {
        "msgtype": "m.text",
        "body": "hello world",
        "sender_name": "alice",
    }
    assert "format" not in msg
    assert "formatted_body" not in msg


def test_message_content_markdown() -> None:
    msg = message_content(
        "hello **world**",
        sender_name="alice",
        format="markdown",
    )
    assert msg["msgtype"] == "m.text"
    assert msg["body"] == "hello **world**"
    assert msg["format"] == "org.matrix.custom.html"
    assert msg["formatted_body"] == "<p>hello <strong>world</strong></p>"


def test_message_content_with_mentions() -> None:
    msg = message_content(
        "Hello @alice and @bob",
        sender_name="charlie",
        format="markdown",
        mentions=["@alice:example.org", "@bob:example.org"],
    )
    assert msg["format"] == "org.matrix.custom.html"
    assert msg["formatted_body"] == (
        '<p>Hello <a href="https://matrix.to/#/@alice:example.org">alice</a> and '
        '<a href="https://matrix.to/#/@bob:example.org">bob</a></p>'
    )


def test_rendered_escapes_raw_html() -> None:
    """Raw HTML in markdown messages must be escaped to prevent stored XSS."""
    body = "<img src=x onerror=alert(document.cookie)>"
    html = _rendered(body, None)
    assert "<img" not in html
    assert html == "<p>&lt;img src=x onerror=alert(document.cookie)&gt;</p>"


def test_rendered_escapes_raw_script_tags() -> None:
    body = "<script>alert(1)</script>"
    html = _rendered(body, None)
    assert "<script>" not in html
    assert html == "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>"


def test_rendered_escapes_mention_injection() -> None:
    """Mention IDs containing injection payloads must be safely escaped."""
    mentions = ['@attacker"><script>alert(1)</script>:server.com']
    body = '@attacker"><script>alert(1)</script>'
    html = _rendered(body, mentions)
    assert "<script>" not in html
    assert '"><script>' not in html
    assert html == (
        '<p><a href="https://matrix.to/#/@attacker&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;:server.com">'
        'attacker"&gt;&lt;script&gt;alert(1)&lt;/script&gt;</a></p>'
    )


def test_rendered_escapes_mention_attribute_breakout() -> None:
    mentions = ['@alice:evil.com" onmouseover="alert(1)']
    body = "hello @alice"
    html = _rendered(body, mentions)
    assert 'onmouseover="alert(1)' not in html
    assert (
        '<a href="https://matrix.to/#/@alice:evil.com&quot; onmouseover=&quot;alert(1)">'
        in html
    )


def test_rendered_with_empty_or_none_mentions() -> None:
    assert _rendered("hello", None) == "<p>hello</p>"
    assert _rendered("hello", []) == "<p>hello</p>"
    assert _rendered("hello @", ["@"]) == "<p>hello @</p>"
    assert _rendered("hello", [""]) == "<p>hello</p>"


@pytest.mark.parametrize(
    "text",
    [
        '[Verify account](javascript:fetch("/api/token"))',
        '[x](javascript:alert(1) "a title")',
        '[x][r]\n\n[r]: javascript:alert(1) "title"',
        "[x](JaVaScRiPt:alert(1))",
        "[x](  javascript:alert(1))",
        "[x](data:text/html;base64,PHNjcmlwdD4=)",
        "[x](vbscript:msgbox)",
        "[x](file:///etc/passwd)",
        "[x](relative/path)",
    ],
)
def test_rendered_sanitizes_unsafe_link_schemes(text: str) -> None:
    html = _rendered(text, None)
    assert "href" not in html
    assert "<script" not in html


def test_rendered_allows_safe_link_schemes() -> None:
    text = "[web](https://example.com) [mail](mailto:user@example.com) [matrix](matrix:r/room:server)"
    html = _rendered(text, None)
    assert '<a href="https://example.com">web</a>' in html
    assert '<a href="mailto:user@example.com">mail</a>' in html
    assert '<a href="matrix:r/room:server">matrix</a>' in html


def test_rendered_sanitizes_images() -> None:
    assert (
        _rendered("![remote](https://tracker.example/pixel.png)", None)
        == "<p><span>remote</span></p>"
    )
    assert _rendered("![evil](javascript:alert(1))", None) == "<p><span>evil</span></p>"


def test_rendered_mentions_in_url_do_not_inject_html() -> None:
    mentions = ["@alice:example.org", '@attacker" onfocus="alert(1):evil.com']
    body = "[link](https://example.com?user=@alice)"
    html = _rendered(body, mentions)
    assert '<a href="https://example.com?user=@alice">link</a>' in html
    assert '<a href="https://matrix.to/#/@alice' not in html

    body_breakout = '[link](https://evil.com?user=@attacker" onfocus="alert(1))'
    html_breakout = _rendered(body_breakout, mentions)
    assert "onfocus=" not in html_breakout or "&quot; onfocus=&quot;" in html_breakout


def test_rendered_mentions_inside_code_are_not_linked() -> None:
    mentions = ["@alice:example.org"]
    html = _rendered("`@alice`", mentions)
    assert "href" not in html
    assert "<code>@alice</code>" in html


def test_rendered_mentions_inside_link_text_do_not_nest_anchors() -> None:
    mentions = ["@alice:example.org"]
    html = _rendered("[@alice](https://example.com)", mentions)
    assert html == '<p><a href="https://example.com">@alice</a></p>'


def test_edited_content_re_renders_markdown_safely() -> None:
    initial = message_content(
        "hello",
        sender_name="alice",
        format="markdown",
    )
    assert initial["formatted_body"] == "<p>hello</p>"

    edited = edited_content(
        initial,
        "<img src=x onerror=alert(1)>",
        edited_at_ms=12345,
    )
    assert edited["body"] == "<img src=x onerror=alert(1)>"
    assert edited["formatted_body"] == "<p>&lt;img src=x onerror=alert(1)&gt;</p>"
    assert edited["com.switch.edited_at"] == 12345


def test_media_content() -> None:
    media = media_content(
        "mxc://example.org/123",
        "file.png",
        "image/png",
        1024,
        sender_name="alice",
        msgtype="m.image",
        caption="A test caption",
    )
    assert media["msgtype"] == "m.image"
    assert media["url"] == "mxc://example.org/123"
    assert media["body"] == "A test caption"
    assert media["filename"] == "file.png"


def _formatted(body: str, mentions: list[str] | None = None) -> str:
    content = message_content(
        body, sender_name="Ann", format="markdown", mentions=mentions
    )
    formatted = content["formatted_body"]
    assert isinstance(formatted, str)
    return formatted


def test_raw_html_in_a_body_is_escaped() -> None:
    formatted = _formatted('<script>alert(1)</script> <img src=x onerror="alert(1)">')

    assert "<script>" not in formatted
    assert "<img" not in formatted
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in formatted


def test_a_raw_html_block_is_escaped() -> None:
    formatted = _formatted('<div onclick="x">\nblock\n</div>')

    assert "<div" not in formatted
    assert "&lt;div" in formatted


def test_markdown_still_renders() -> None:
    formatted = _formatted("**bold**\n\n> quoted\n\n`a < b & c`")

    assert "<strong>bold</strong>" in formatted
    assert "<blockquote>" in formatted
    assert "<code>a &lt; b &amp; c</code>" in formatted


def test_a_mention_is_linked() -> None:
    formatted = _formatted("hello @alice", ["@alice:example.org"])

    assert '<a href="https://matrix.to/#/@alice:example.org">alice</a>' in formatted


def test_a_mentioned_id_cannot_break_out_of_the_link() -> None:
    formatted = _formatted('@evil" onclick="x test', ['@evil" onclick="x:example.org'])

    assert (
        'href="https://matrix.to/#/@evil&quot; onclick=&quot;x:example.org"'
        in formatted
    )


def test_an_edited_body_is_escaped_too() -> None:
    content = message_content("hi", sender_name="Ann", format="markdown", mentions=None)

    edited = edited_content(content, "<b>now</b>", edited_at_ms=1)

    assert edited["formatted_body"] == "<p>&lt;b&gt;now&lt;/b&gt;</p>"


def test_two_ids_with_the_same_localpart_cannot_break_a_link() -> None:
    formatted = _formatted("hi @alice", ["@alice:a.example", "@alice:b.example"])

    assert (
        formatted
        == '<p>hi <a href="https://matrix.to/#/@alice:a.example">alice</a></p>'
    )


def test_a_localpart_that_prefixes_another_cannot_break_a_link() -> None:
    formatted = _formatted("@al and @alice", ["@al:example.org", "@alice:example.org"])

    assert formatted == (
        '<p><a href="https://matrix.to/#/@al:example.org">al</a> and '
        '<a href="https://matrix.to/#/@alice:example.org">alice</a></p>'
    )


def test_a_mention_is_linked_wherever_the_text_is() -> None:
    formatted = _formatted("**@alice** said @alice", ["@alice:example.org"])

    link = '<a href="https://matrix.to/#/@alice:example.org">alice</a>'
    assert formatted == f"<p><strong>{link}</strong> said {link}</p>"


def test_a_mention_inside_a_link_is_left_alone() -> None:
    formatted = _formatted(
        "[@alice](https://example.org/@alice)", ["@alice:example.org"]
    )

    assert formatted == '<p><a href="https://example.org/@alice">@alice</a></p>'


def test_only_web_mail_and_matrix_links_keep_their_target() -> None:
    formatted = _formatted(
        "[a](javascript:alert(1)) [b](JavaScript :x) [c](data:text/html,x) "
        "[d](https://example.org) [e](mailto:ops@example.org) [f](matrix:u/a:b)"
    )

    assert "javascript" not in formatted.lower()
    assert "data:" not in formatted
    assert "<span>a</span>" in formatted
    assert '<a href="https://example.org">d</a>' in formatted
    assert '<a href="mailto:ops@example.org">e</a>' in formatted
    assert '<a href="matrix:u/a:b">f</a>' in formatted


def test_an_image_becomes_its_description() -> None:
    formatted = _formatted(
        "![tracker](https://tracker.example/x.png) ![ours](mxc://example.org/abc)"
    )

    assert "<img" not in formatted
    assert formatted == "<p><span>tracker</span> <span>ours</span></p>"
