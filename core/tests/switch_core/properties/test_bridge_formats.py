"""What the bridge does to a body's text on its way to a platform keeps what
the body said: split to fit a platform's limit (`bridge.split-preserves-content`),
and translated to Slack's markup and back (`bridge.slack-markup-roundtrip`).

Pure functions, so each property runs many more examples than a machine.
"""

from __future__ import annotations

import re
from collections import Counter

import hypothesis.strategies as st
import pytest
from hypothesis import given, note, settings

from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
    SlackUser,
)


def _many() -> settings:
    """The profile's examples, twenty times over: each is microseconds."""
    current = settings()
    return settings(current, max_examples=current.max_examples * 20)


# ── Splitting ────────────────────────────────────────────────────────────────

_WORD = st.text(
    alphabet=st.characters(
        codec="utf-8",
        categories=["L", "N", "P", "S"],
        exclude_characters="`~",
    ),
    min_size=1,
    max_size=12,
)
# A word with no space to break at, longer than any limit drawn.
_LONG_WORD = st.text(alphabet="abcdefghij", min_size=60, max_size=400)
_PROSE = st.lists(st.one_of(_WORD, _WORD, _WORD, _LONG_WORD), max_size=40).map(" ".join)
_FENCE = st.sampled_from(["```", "````", "~~~", "~~~~"])
_INFO = st.sampled_from(["", "python", "ts", "json", "md"])
_INDENT = st.sampled_from(["", " ", "   ", "    "])
_TRAILING_SPACE = st.sampled_from(["", " ", "   "])


@st.composite
def _blocks(draw: st.DrawFn) -> list[str]:
    """Lines of one block: prose, a blank line, a fenced code block (closed
    or, last of all, left open; indented 0–4 spaces, with optional inner
    non-closing fence-shaped lines and trailing whitespace on closers), or a
    line that starts with backticks and is not a fence."""
    kind = draw(st.sampled_from(["prose", "blank", "code", "ticks"]))
    if kind == "prose":
        return [draw(_INDENT) + draw(_PROSE)]
    if kind == "blank":
        return [""]
    if kind == "ticks":
        return [f"```{draw(_WORD)}``` {draw(_PROSE)}"]
    fence = draw(_FENCE)
    other = "~~~" if fence[0] == "`" else "```"
    inner_line = st.one_of(
        _PROSE,
        st.just(f"{fence} not a close"),
        st.just(other),
        st.just("    " + fence),
        st.just(fence[:-1]) if len(fence) > 3 else _PROSE,
    )
    body = draw(st.lists(inner_line, max_size=8))
    closed = draw(st.booleans())
    open_indent = draw(_INDENT)
    close_indent = draw(_INDENT)
    info = draw(_INFO)
    if fence[0] == "~" and draw(st.booleans()):
        info = f" {info}`x"
    closer = close_indent + fence + draw(_TRAILING_SPACE)
    return [open_indent + fence + info, *body, *([closer] if closed else [])]


@st.composite
def _markdown(draw: st.DrawFn) -> str:
    blocks = draw(st.lists(_blocks(), min_size=1, max_size=12))
    return "\n".join(line for block in blocks for line in block)


_FENCE_LINE = re.compile(r"^ {0,3}(`{3,}[^`]*|~{3,}.*)$")


def _fence_line(line: str) -> bool:
    """Whether `line` opens or closes a fence: a run of three or more
    backticks with no backtick after it, or of tildes (`chunking.py`)."""
    return _FENCE_LINE.match(line) is not None


def _text(content: str) -> str:
    """What `content` says: every character but whitespace, in order, with
    actual opening/closing fence lines left out (keeping inner code lines that
    merely look like another fence)."""
    kept: list[str] = []
    marker: str | None = None
    for line in content.split("\n"):
        text = line.lstrip(" ")
        indent = len(line) - len(text)
        run = len(text) - len(text.lstrip(text[:1])) if text[:1] in "`~" else 0
        if marker is None:
            if indent <= 3 and run >= 3 and _fence_line(line):
                marker = text[:run]
                continue
        elif (
            indent <= 3
            and text.startswith(marker[0])
            and run >= len(marker)
            and not text[run:].strip()
        ):
            marker = None
            continue
        kept.append("".join(line.split()))
    return "".join(kept)


def _open_at_end(part: str) -> bool:
    """Whether a fence `part` opens is still open at its end."""
    marker: str | None = None
    for line in part.split("\n"):
        text = line.lstrip(" ")
        if len(line) - len(text) > 3:
            continue
        run = len(text) - len(text.lstrip(text[:1])) if text[:1] in "`~" else 0
        if marker is None:
            if run >= 3 and _fence_line(line):
                marker = text[:run]
        elif (
            text.startswith(marker[0]) and run >= len(marker) and not text[run:].strip()
        ):
            marker = None
    return marker is not None


@pytest.mark.property("bridge.split-preserves-content")
@settings(_many())
@given(content=_markdown(), limit=st.integers(min_value=40, max_value=400))
def test_a_split_fits_the_limit_and_keeps_what_was_said(
    content: str, limit: int
) -> None:
    parts = split_markdown(content, limit)
    note(f"parts: {parts!r}")

    for part in parts:
        assert len(part) <= limit, f"a part of {len(part)} over the limit {limit}"
    assert _text("\n".join(parts)) == _text(content), "the split lost or changed text"
    # A fence torn in half renders the rest of the part as plain text.
    unclosed_in_source = _open_at_end(content)
    for index, part in enumerate(parts):
        if index == len(parts) - 1 and unclosed_in_source:
            continue
        assert not _open_at_end(part), f"part {index} leaves a fence open"


@pytest.mark.property("bridge.split-preserves-content")
@settings(_many())
@given(
    fence=_FENCE,
    info=_INFO,
    indent=st.sampled_from(["", " ", "   "]),
    code_lines=st.lists(_WORD, min_size=15, max_size=40),
    limit=st.integers(min_value=60, max_value=140),
)
def test_a_split_code_block_reopens_with_its_marker_and_language(
    fence: str,
    info: str,
    indent: str,
    code_lines: list[str],
    limit: int,
) -> None:
    """When a fenced code block is split across parts, every earlier part closes
    with the block's own marker and every reopened part starts with the block's
    marker and language info string."""
    body = f"{indent}{fence}{info}\n" + "\n".join(code_lines) + f"\n{indent}{fence}"
    parts = split_markdown(body, limit)
    note(f"parts: {parts!r}")

    expected_reopener = fence + info if len(fence + info) <= limit // 4 else fence
    for index, part in enumerate(parts):
        assert len(part) <= limit
        assert not _open_at_end(part), f"part {index} leaves a fence open"
    if len(parts) > 1:
        for part in parts[:-1]:
            assert part.endswith(f"\n{fence}")
        for part in parts[1:]:
            assert part.startswith(f"{expected_reopener}\n")


@pytest.mark.property("bridge.split-preserves-content")
@settings(_many())
@given(
    lines=st.lists(_WORD.map(lambda w: w * 3), min_size=1, max_size=60),
    limit=st.integers(min_value=40, max_value=400),
)
def test_a_split_on_line_boundaries_joins_back_to_the_original(
    lines: list[str], limit: int
) -> None:
    """With no fence to close and no line longer than the limit, the parts
    are the original's lines, cut between them."""
    content = "\n".join(line[:limit] for line in lines)

    assert "\n".join(split_markdown(content, limit)) == content


# ── Slack ────────────────────────────────────────────────────────────────────

_PEOPLE = {
    "alice": "U0ALICE",
    "bob": "U0OTHER",
    "bob.smith": "U0BOB",
    "carol-x": "W0CAROL",
}
_AGENT_GROUPS = {
    "opsbot": "S0OPSBOT",
}


def _slack() -> SlackAdapter:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test", app_token="xapp-test", workspace_id="T123"
        )
    )
    adapter.set_tenant_id("tenant-1")
    adapter._bot_user_id = "U0BOT"
    for name, user_id in _PEOPLE.items():
        adapter._remember_mention_target(name, user_id)
        adapter._user_cache[user_id] = SlackUser(name=name, display_name=name)
    for name, group_id in _AGENT_GROUPS.items():
        adapter._agent_group_ids[name] = group_id
    return adapter


_PLAIN = st.text(
    alphabet=st.characters(
        codec="utf-8",
        categories=["L", "N"],
        include_characters=" ,;:!?'\"&<>.()",
    ),
    min_size=1,
    max_size=20,
).filter(lambda text: not re.search(r"&(?:amp|lt|gt);", text))
_MENTION = st.tuples(
    st.sampled_from(sorted(_PEOPLE)),
    st.sampled_from(["", ".", "...", "-", "_", ",", "!", "?", ":"]),
).map(lambda m: f"@{m[0]}{m[1]}")
# Path segments with balanced parentheses, as in an encyclopedia's
# `Mercury_(planet)`; Markdown ends a link at an unbalanced one.
_SEGMENT = st.one_of(
    st.text(alphabet="abcxyz019-_", min_size=1, max_size=8),
    st.tuples(
        st.text(alphabet="abcxyz", min_size=1, max_size=6),
        st.text(alphabet="abcxyz", min_size=1, max_size=6),
    ).map(lambda s: f"{s[0]}_({s[1]})"),
)
_URL = st.tuples(
    st.sampled_from(["https://docs.example.com", "https://en.example.org"]),
    st.lists(_SEGMENT, max_size=3),
    st.sampled_from(["", "?a=1&b=2"]),
).map(lambda u: "/".join([u[0], *u[1]]) + u[2])
_LINK = st.tuples(
    st.text(alphabet="abc xyz019", min_size=1, max_size=12).map(str.strip).filter(bool),
    _URL,
).map(lambda link: f"[{link[0]}]({link[1]})")


# Text a body may hold that is markup on Slack: its own mention and link
# syntax spelled out. (An entity spelled out, such as `&amp;`, is shown
# decoded on Slack, a known gap: `_render_outbound` keeps entities, because
# escaped labels are inlined into the bodies it translates.)
_MARKUP = st.sampled_from(
    [
        "<@U0ALICE>",
        "<@U0ADMIN1234>",
        "<https://a.example|b>",
        "<!here>",
        "<!here|here>",
        "<!channel>",
        "<!subteam^S0123456>",
        "<!subteam^S0123456|@oncall>",
        "<#C1>",
        "[test](!subteam^S0123456)",
        "![test](!subteam^S0123456)",
        "[ping](@U0ADMIN1234)",
        "![ping](@U0ADMIN1234)",
        "[all](!channel)",
        "a<b",
        "x & y",
    ]
)


@st.composite
def _body(draw: st.DrawFn) -> str:
    pieces = draw(
        st.lists(st.one_of(_PLAIN, _MENTION, _LINK, _MARKUP), min_size=1, max_size=8)
    )
    return " ".join(pieces)


@pytest.mark.property("bridge.slack-markup-roundtrip")
@settings(_many())
@given(body=_body())
def test_a_body_sent_to_slack_reads_back_as_written(body: str) -> None:
    """Out through `translate_outbound` and back through `translate_inbound`,
    which reads Slack's markup and entities as Slack does: what a person on
    Slack is shown, read back into Switch, is what the body said, with the
    people it names mentioned and its links linked."""
    adapter = _slack()
    sent = adapter.translate_outbound(body)
    note(f"sent to Slack: {sent!r}")

    assert adapter.translate_inbound(sent) == body


@pytest.mark.property("bridge.slack-markup-roundtrip")
@settings(_many())
@given(body=_body())
def test_a_known_person_named_in_a_body_is_mentioned_on_slack(body: str) -> None:
    adapter = _slack()
    sent = adapter.translate_outbound(body)
    counts = Counter(
        re.findall(r"(?:^|(?<=\s))@([a-z.-]+?)(?:\.\.\.|[.,!?:_-])?(?=\s|$)", body)
    )
    note(f"sent to Slack: {sent!r}")

    for name, user_id in _PEOPLE.items():
        assert sent.count(f"<@{user_id}>") == counts[name], (
            f"@{name} mention count mismatch"
        )


@pytest.mark.property("bridge.slack-markup-roundtrip")
@settings(_many())
@given(body=_body())
def test_a_link_in_a_body_is_one_slack_link_to_its_url(body: str) -> None:
    """Read back, a broken link can still look whole; on Slack it links
    somewhere else."""
    sent = _slack().translate_outbound(body)
    note(f"sent to Slack: {sent!r}")

    for label, url in re.findall(r"\[([^\]]+)\]\((https://\S+?)\)(?=\s|$)", body):
        escaped_url = url.replace("&", "&amp;")
        assert f"<{escaped_url}|{label}>" in sent, (
            f"[{label}]({url}) is not a Slack link"
        )


# What the translation writes on Slack: a mention of a known person, a known
# agent user-group mention, or a link. Unknown `<@U...>` and `<!subteam^...>`
# tokens are NOT matched, so an unescaped raw mention in the body fails.
_KNOWN_USERS = "|".join(map(re.escape, _PEOPLE.values()))
_KNOWN_GROUPS = "|".join(map(re.escape, _AGENT_GROUPS.values()))
_WRITTEN = re.compile(
    rf"<@(?:{_KNOWN_USERS})>|<!subteam\^(?:{_KNOWN_GROUPS})>|<https://[^|>\s]+\|[^>]+>"
)


@pytest.mark.property("bridge.slack-markup-roundtrip")
@settings(_many())
@given(body=_body())
def test_only_the_translation_writes_slack_markup(body: str) -> None:
    """A body that spells out Slack's syntax shows it as text: no mention,
    link or broadcast it did not ask for in Switch's own terms."""
    sent = _slack().translate_outbound(body)
    note(f"sent to Slack: {sent!r}")

    assert "<" not in _WRITTEN.sub("", sent), "the body wrote Slack markup"
    # Slack's format asks for every `&` escaped; a bare one reads as text
    # today, so the round trip alone does not see it.
    assert not re.search(r"&(?!(?:amp|lt|gt);)", sent), "a bare & sent to Slack"


@pytest.mark.property("bridge.slack-markup-roundtrip")
@settings(_many())
@given(
    label=st.text(
        alphabet=st.characters(
            codec="utf-8",
            categories=["L", "N"],
            include_characters=" <>&",
        ),
        min_size=1,
        max_size=24,
    )
    .map(str.strip)
    .filter(bool),
)
def test_escaped_labels_agent_groups_and_app_mentions_survive_slack_translation(
    label: str,
) -> None:
    """An already-escaped display label is not double-escaped, agent groups
    resolve to `<!subteam^...>`, and the app's own mention stays live while
    arbitrary `<@U...>` text stays escaped."""
    adapter = _slack()
    escaped_label = adapter.escape_label_for_body(label)
    assert isinstance(escaped_label, str)
    assert "<" not in escaped_label and ">" not in escaped_label
    assert not re.search(r"&(?!(?:amp|lt|gt);)", escaped_label)
    assert adapter.translate_inbound(escaped_label).replace("\u200b", "") == label
    body = (
        f"*{escaped_label}* ask @opsbot or "
        f"{adapter.render_app_mention('U0BOT')} not <@U0STRANGER>"
    )
    sent = adapter.translate_outbound(body)

    assert f"*{escaped_label}*" in sent
    assert "<!subteam^S0OPSBOT>" in sent
    assert "<@U0BOT>" in sent
    assert "&lt;@U0STRANGER&gt;" in sent
    assert "<@U0STRANGER>" not in sent
