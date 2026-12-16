"""A skill file that is saved can be delivered, and saving rewrites only the
header's `name` and `description` (`skills.saved-skill-renders`).

A SKILL.md opens with a YAML header. Saving sets the header's `name` to the
skill's name and its `description` to the one sent, editing those two lines
in place so the comments and other keys a person wrote stay as written. The
text that is stored is rendered again each time the skill is delivered to an
agent, and a skill whose header no longer renders is skipped there. So a
save that accepts a header the delivery refuses leaves a skill that looks
saved and never arrives.

The saves here are generated: files with and without a header, headers with
comments, extra keys, quoted and block values, a name or description that is
not text or runs over several lines, nesting up to and past the limit,
anchors, and a header past the size limit, saved under names and
descriptions YAML would read as something other than text. What a kept
header is, and what a save may change, are written out below, apart from the
code that saves.

Pure functions, so each property runs many more examples than a machine.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

import hypothesis.strategies as st
import pytest
import yaml
from hypothesis import assume, example, given, note, settings

from switch_core.skill_limits import get_skill_limits
from switch_core.skill_validation import (
    get_skill_delivery_warning_cached,
    render_skill_markdown,
    render_skill_markdown_cached,
    validate_skill_content,
    validate_skill_description,
)


def _many() -> settings:
    """The profile's examples, twenty times over: each is microseconds."""
    current = settings()
    return settings(current, max_examples=current.max_examples * 20)


# One part of a header as a person wrote it: whether it is the `name`, the
# `description` or anything else, and its lines.
Entry = tuple[str, tuple[str, ...]]


@dataclass(frozen=True)
class _Save:
    """What a save is handed. A generated file also says how it was written,
    so that what was kept can be compared with it."""

    name: str
    description: str
    # False when the description was sent with the save, and an empty one
    # means "clear it"; True when the header's own may stand in for it.
    header_may_describe: bool
    content: str
    header: tuple[Entry, ...] | None = None
    newline: str = "\n"
    after_header: str = ""


# ── The doors ────────────────────────────────────────────────────────────────


def _saved(save: _Save) -> str | None:
    """The text a save stores, or None when the save is refused. Every door
    (the gateway routes, an import, an agent's `save_skill`) does these three
    steps, and answers a ValueError as a refusal; anything else is a crash."""
    try:
        description = validate_skill_description(save.description)
        return validate_skill_content(
            render_skill_markdown(
                save.name,
                description,
                save.content,
                fallback_to_frontmatter=save.header_may_describe,
            )
        )
    except ValueError:
        return None


# ── What a kept header is ────────────────────────────────────────────────────

_YAML = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_TEXT = "tag:yaml.org,2002:str"


def _split(saved: str) -> tuple[list[str], str]:
    """A stored file's header lines and what follows its header."""
    newline = "\r\n" if saved.startswith("---\r\n") else "\n"
    opening, closing = f"---{newline}", f"{newline}---{newline}"
    assert saved.startswith(opening), "stored without a header"
    assert closing in saved, "stored with a header that never closes"
    end = saved.index(closing)
    return saved[len(opening) : end].split(newline), saved[end + len(closing) :]


def _text_at(root: yaml.Node | None, key: str) -> str | None:
    """What the header says for `key`, when that is text."""
    if not isinstance(root, yaml.MappingNode):
        return None
    for key_node, value in root.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            if isinstance(value, yaml.ScalarNode) and value.tag == _TEXT:
                return str(value.value)
            return None
    return None


def _levels(root: yaml.Node) -> int:
    deepest, waiting = 0, [(root, 1)]
    while waiting:
        node, level = waiting.pop()
        deepest = max(deepest, level)
        if isinstance(node, yaml.MappingNode):
            for pair in node.value:
                waiting.extend((part, level + 1) for part in pair)
        elif isinstance(node, yaml.SequenceNode):
            waiting.extend((item, level + 1) for item in node.value)
    return deepest


def _why_not_kept(lines: list[str], name: str) -> str | None:
    """Why this header is not one a skill may keep, or None."""
    header = "\n".join(lines)
    limits = get_skill_limits()
    if len(header.encode()) > limits.max_frontmatter_bytes:
        return f"is larger than {limits.max_frontmatter_bytes} bytes"
    for line in lines:
        if line.strip() == "?" or line.lstrip(" \t").startswith(("? ", "?\t")):
            return "has a key written with `?`, which an edit in place cannot see"
    for event in yaml.parse(header, Loader=_YAML):
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            return "has an anchor or an alias, which can expand without limit"
    root = yaml.compose(header, Loader=_YAML)
    if (
        not isinstance(root, yaml.MappingNode)
        or root.flow_style
        or root.start_mark.column
    ):
        return "is not a list of keys at the left margin"
    keys = [key for key, _ in root.value]
    if not all(isinstance(key, yaml.ScalarNode) for key in keys):
        return "has a key that is not a word"
    if len({key.value for key in keys}) != len(keys):
        return "has the same key twice"
    if _levels(root) > limits.max_frontmatter_depth:
        return f"nests deeper than {limits.max_frontmatter_depth} levels"
    if _text_at(root, "name") != name:
        return f"does not name the skill {name!r}"
    return None


# ── What a save may change ───────────────────────────────────────────────────


def _as_written(save: _Save) -> list[str]:
    assert save.header is not None
    return [line for _, lines in save.header for line in lines]


def _as_edited(save: _Save) -> list[tuple[str, str]]:
    """The header's lines after an edit: each other line as it was, ("kept",
    the line), and the edit's own two as ("name", "") and ("description", ""),
    in place of what was there, or else `name` first and `description` after
    it."""
    assert save.header is not None
    lines: list[tuple[str, str]] = []
    for what, written in save.header:
        if what == "other":
            lines.extend(("kept", line) for line in written)
        else:
            lines.append((what, ""))
    if ("name", "") not in lines:
        lines.insert(0, ("name", ""))
    if ("description", "") not in lines:
        lines.insert(lines.index(("name", "")) + 1, ("description", ""))
    return lines


def _description_kept(save: _Save, description: str) -> str:
    """The description the stored header should give."""
    if description:
        return description
    if not save.header_may_describe:
        return ""
    if save.header is None:
        return save.name
    written = yaml.compose("\n".join(_as_written(save)), Loader=_YAML)
    return (_text_at(written, "description") or "").strip() or save.name


def _check_only_its_own_lines_changed(save: _Save, saved: str) -> str:
    """Hold a stored file against the generated one it came from. Returns
    which way it was stored: "as written" or "edited"."""
    lines, after = _split(saved)
    header = yaml.compose("\n".join(lines), Loader=_YAML)
    description = validate_skill_description(save.description)
    assert (_text_at(header, "description") or "").strip() == _description_kept(
        save, description
    ), "the stored header gives another description"

    body = save.after_header.lstrip("\r\n")
    newline = save.newline if save.header is not None else "\n"
    assert saved.startswith(f"---{newline}"), "the line endings changed"
    assert after == (f"{newline}{body}" if body else ""), "the body changed"

    if save.header is not None and lines == _as_written(save):
        return "as written"
    expected = [("name", ""), ("description", "")]
    if save.header is not None:
        expected = _as_edited(save)
    assert len(lines) == len(expected), "a header line was added or dropped"
    for line, (what, written) in zip(lines, expected):
        if what == "kept":
            assert line == written, "a header line the save does not own changed"
        else:
            assert line.startswith(f"{what}: "), f"the {what} is not where it was"
    return "edited"


# ── Generated saves ──────────────────────────────────────────────────────────

# Names a skill may have that YAML, left to itself, reads as something else.
_NAMES = st.one_of(
    st.sampled_from(
        ["release-checklist", "notes", "a", "x1", "snake_case", "n" * 64]
        + ["true", "null", "on", "no", "y", "2048", "1e3", "0x1f", "1_000"]
        + ["2026-01-01", "2001-02-30", "0x_", "0-", "1-1", "007"]
    ),
    st.from_regex(r"[a-z0-9][a-z0-9_-]{0,12}", fullmatch=True),
)

# U+0085, U+2028 and U+2029 are left out: YAML reads them as line breaks.
_ANY_TEXT = st.text(
    st.characters(exclude_characters="\x00\x85\u2028\u2029", exclude_categories=["Cs"]),
    max_size=30,
)
_PLAIN_DESCRIPTION = "What it does, and when to use it."
_DESCRIPTIONS = st.one_of(
    st.just(""),
    st.just(_PLAIN_DESCRIPTION),
    st.sampled_from(
        [
            "  padded  ",
            "Use when: deploying",
            "ends with a colon:",
            "- starts like a list",
            "# starts like a comment",
            "has a # in it",
            '"quoted"',
            "it's",
            "back\\slash",
            "tab\tseparated",
            "two\nlines",
            "three\r\nlines\n\nwith a gap",
            "true",
            "2048",
            "null",
            "~",
            "2001-02-30",
            "[brackets]",
            "{braces}",
            "see " + "[" * 17,
            "ünïcödé 🎉",
            "*star",
            "&and",
            "!bang",
            "%percent",
            "@at",
            "`tick`",
            "|",
            ">",
            "a: b: c",
            "---",
            "\ufeffmarked",
            "bell\x07",
            "x" * 1024,
            "x" * 1025,
        ]
    ),
    _ANY_TEXT,
)

_NOT_TEXT = ["2048", "1.0", "true", "on", "null", "2026-01-01", "[a, b]", "", "{a: 1}"]


_LIST_AT_THE_MARGIN = ("- a list", "- at the margin")


def _as_wanted(key: str, wanted: str) -> st.SearchStrategy[tuple[str, ...]]:
    """Ways a person writes the `name` or the `description` the save wants."""
    return st.sampled_from(
        [
            (f"{key}: {wanted}",),
            (f'{key}: "{wanted}"',),
            (f"{key}: '{wanted}'",),
            (f"{key}:   {wanted}   # with a comment",),
            (f'"{key}": {wanted}',),
            (f"{key}: >-", f"  {wanted}"),
        ]
    )


def _owned(key: str, wanted: str) -> st.SearchStrategy[tuple[str, ...]]:
    """Ways a person writes the `name` or the `description`: as the save
    wants it, where an edit has nothing to do, or as something else."""
    one_line = [
        f"'{key}': Another One",
        f"{key} : spaced",
        f"{key}: something-else",
        *(f"{key}: {value}".rstrip() for value in _NOT_TEXT),
    ]
    several_lines = [
        (f"{key}: |", "  a block", "", "  of text"),
        (f"{key}: plain words", "  carried over"),
        (f'{key}: "quoted and', '  carried over"'),
        (f'{key}: "quoted and', 'carried over at the margin"'),
        (f"{key}: 'single quoted and", "carried '' over'"),
        (f"{key}:", "  nested: 1", "  # with a comment", f"  {key}: inner"),
        (f"{key}:", *_LIST_AT_THE_MARGIN),
        (f"{key}: [a list,", "  carried over]"),
    ]
    return st.one_of(
        _as_wanted(key, wanted),
        st.sampled_from(one_line).map(lambda line: (line,)),
        st.sampled_from(several_lines),
    )


def _nested(keys: int) -> tuple[str, ...]:
    """A block of `keys` keys, each inside the one before."""
    lines = ["  " * level + f"k{level}:" for level in range(keys)]
    return (*lines[:-1], lines[-1] + " v")


# Keys people write beside the name and description, each a different key.
# Left out, because it fails today (reported; the second test at the foot of
# this file): a quoted value carried over to the margin, with a line there
# that reads as `name:` or `description:`. The save takes that line for its
# own.
_OTHER_KEYS: list[tuple[str, ...]] = [
    ("allowed-tools: Read, Grep",),
    ("license: MIT  # spdx",),
    ("version: 1.0",),
    ("enabled: true",),
    ("when: 2026-01-01",),
    ("nothing:",),
    ('title: "Quoted: with a colon"',),
    ("note: 'it''s quoted'",),
    ("path: C:\\Users\\dir",),
    ('glyphs: "' + "[" * 20 + '"',),
    ("see: note [1] and {2}",),
    ("tags: [a, b]",),
    ("steps:", "- one", "- two"),
    (
        "metadata:",
        "  author: someone",
        "  # a comment inside",
        "  name: inner-name",
        "  description: inner description",
    ),
    ("notes: |", "  name: looks-like-a-key", "", "  description: so does this"),
    ("folded: >", "  some", "  words"),
    ("carried: one", "  two"),
    ('"quoted key": value',),
    ("Name: Capital",),
    ("names: plural",),
    ("description_long: longer",),
    ("título: ñandú 🎉",),
    ("url: https://example.com/a?b=c#d",),
    ("answers: {yes: 1, no: 2}",),
    ("bin: !!binary aGk=",),
    ("flow: " + "[" * 15 + "]" * 15,),
    _nested(15),
]
_COMMENTS_AND_GAPS: list[tuple[str, ...]] = [
    ("# a comment",),
    ("#",),
    ("#no space",),
    ("# name: not-the-name",),
    ("# description: nor this",),
    ("# it's got [[[[[[[[[[[[[[[[[[[[ and a quote",),
    ("",),
]
# Lines a header may or may not be kept with. None starts with a space, so
# none can be read as carrying on the entry above it.
_ODD: list[tuple[str, ...]] = [
    ("flow: " + "[" * 16 + "]" * 16,),
    ("flow: " + "[" * 40 + "]" * 40,),
    ("flow: " + "[" * 2000 + "]" * 2000,),
    ("flow: " + "{a: " * 17 + "1" + "}" * 17,),
    ("open: " + "[" * 3000,),
    ("it's: an apostrophe", "flow: " + "[" * 17 + "]" * 17),
    _nested(16),
    _nested(17),
    _nested(40),
    ("unclosed: [a, b",),
    ('unclosed: "quote',),
    ("base: &base 1",),
    ("base: &base {a: 1}", "copy: *base"),
    ("<<: {merged: 1}",),
    ("? complex", ": key"),
    ("?",),
    ("filler: " + "x" * 5000,),
    ("padding: " + "y" * 5000,),
    ("bulk: " + "z" * 9000,),
    ("license: MIT", "license: Apache-2.0"),
    ("key without a colon",),
    (": no key",),
    ("- a list item",),
    ("...",),
    ("@reserved: indicator",),
    ("%directive",),
    ("tagged: !!python/object:os.system x",),
    ("a-set: !!set {a, b}",),
    ("no-such-day: 2001-02-30",),
    ("bell: \x07",),
    ("marked: \ufeff",),
    ("tab:\tvalue",),
    ("key:value",),
    ("trailing: space   ",),
    ('"": empty key',),
    ("1: numeric key",),
    ("true: boolean key",),
    ("[a, b]: list key",),
    ("{a: 1}: mapping key",),
]
# Whole files whose header is not a list of keys at the margin, or is not
# closed. Nothing is claimed about how they are kept, only that they are.
_OTHER_FILES = [
    "---\n{name: flow, description: mapping}\n---\n# Hi\n",
    "---\n  name: indented\n  description: keys\n---\n# Hi\n",
    "---\n\tname: tabbed\n---\n# Hi\n",
    "---\njust words\n---\n# Hi\n",
    "---\n- a\n- list\n---\n# Hi\n",
    "---\nname: no-closing-line\n# Hi\n",
    "---\nname: x\n--- trailing words\n# Hi\n",
    "--\nname: short-fence\n--\n# Hi\n",
    " ---\nname: indented-fence\n---\n# Hi\n",
    "# Hi\n\n---\nname: not-at-the-top\n---\n",
    "---\nname: x\r\nmixed: endings\r\n---\n# Hi\n",
    "---\nname: x\n\n---\n# Hi\n",
]
_BODIES = st.sampled_from(
    [
        "",
        "# Title\n\nWhat to do.\n",
        "no final newline",
        "\n\n\nafter three blank lines\n",
        "\r\n\r\nWindows\r\nline endings\r\n",
        "---\nlooks: like-a-header\n---\nbut is the body\n",
        "name: not-the-header\n",
        "   indented first line\n",
        "tabs\tand ünïcödé 🎉\n",
    ]
)


@st.composite
def _headers(draw: st.DrawFn, save: tuple[str, str, bool]) -> list[Entry]:
    """Any header: some keys, comments and gaps, now and then a line a header
    may not be kept with, and the name and description written any way."""
    name, _, _ = save
    others = draw(st.lists(st.sampled_from(_OTHER_KEYS), unique=True, max_size=4))
    others += draw(st.lists(st.sampled_from(_COMMENTS_AND_GAPS), max_size=3))
    if draw(st.integers(0, 3)) == 0:
        others += draw(st.lists(st.sampled_from(_ODD), min_size=1, max_size=2))
    entries: list[Entry] = [("other", lines) for lines in others]
    for what, wanted in (("name", name), ("description", _PLAIN_DESCRIPTION)):
        # Mostly once; sometimes not at all, rarely twice.
        times = draw(st.sampled_from([0, 1, 1, 1, 1, 1, 1, 2]))
        entries += [(what, draw(_owned(what, wanted))) for _ in range(times)]
    return list(draw(st.permutations(entries)))


def _yaml_cannot_read(name: str) -> bool:
    """Whether YAML, asked what `name` is, fails: a date with no such day, or
    a number with no digits."""
    try:
        yaml.safe_load(name)
    except ValueError:
        return True
    return False


def _is_skipped_today(about: tuple[str, str, bool], entries: list[Entry]) -> bool:
    """Left out of the generated saves, because it fails today (reported; the
    first test at the foot of this file). A save that clears the description
    stores the header without one, and delivery writes one in afterwards.
    Where that later edit fails, the skill was saved and is skipped: over a
    description that is a list at the margin, and under a name YAML cannot
    read."""
    name, description, header_may_describe = about
    if description.strip() or header_may_describe:
        return False
    listed = ("description", ("description:", *_LIST_AT_THE_MARGIN))
    return listed in entries or _yaml_cannot_read(name)


@st.composite
def _ordinary_headers(draw: st.DrawFn, save: tuple[str, str, bool]) -> list[Entry]:
    """A header as most are written: the name and description the save
    wants, each once, among other keys and comments."""
    name, description, _ = save
    others = draw(st.lists(st.sampled_from(_OTHER_KEYS), unique=True, max_size=4))
    others += draw(st.lists(st.sampled_from(_COMMENTS_AND_GAPS), max_size=3))
    entries: list[Entry] = [("other", lines) for lines in others]
    entries.append(("name", draw(_as_wanted("name", name))))
    wanted = description.strip() or _PLAIN_DESCRIPTION
    entries.append(("description", draw(_as_wanted("description", wanted))))
    return list(draw(st.permutations(entries)))


@st.composite
def _files_with_a_header(draw: st.DrawFn) -> _Save:
    if draw(st.booleans()):
        about = (draw(_NAMES), draw(_DESCRIPTIONS), draw(st.booleans()))
        entries = draw(_headers(about))
    else:
        plainly = st.sampled_from(["", _PLAIN_DESCRIPTION, "Another, in words."])
        about = (draw(_NAMES), draw(plainly), draw(st.booleans()))
        entries = draw(_ordinary_headers(about))
    assume(not _is_skipped_today(about, entries))
    name, description, header_may_describe = about
    # A gap that ends the header is not kept by an edit; none is written.
    while entries and entries[-1][1] == ("",):
        entries.pop()

    newline = draw(st.sampled_from(["\n", "\n", "\r\n"]))
    lines = [line for _, written in entries for line in written]
    padding = draw(st.sampled_from(["", "", " ", "\t "]))
    content = draw(st.sampled_from(["", "", "\ufeff"])) + f"---{padding}{newline}"
    if lines:
        content += newline.join(lines) + newline
    content += f"---{padding}"
    after_header = ""
    if draw(st.integers(0, 5)):
        after_header = draw(_BODIES)
        content += newline + after_header
    return _Save(
        name,
        description,
        header_may_describe,
        content,
        header=tuple(entries),
        newline=newline,
        after_header=after_header,
    )


@st.composite
def _files_without_a_header(draw: st.DrawFn) -> _Save:
    body = draw(_BODIES.filter(lambda text: not text.startswith("---")))
    marked = draw(st.sampled_from(["", "\ufeff"]))
    return _Save(
        draw(_NAMES),
        draw(_DESCRIPTIONS),
        draw(st.booleans()),
        marked + body,
        after_header=body,
    )


def _other_files() -> st.SearchStrategy[_Save]:
    return st.builds(
        _Save,
        name=_NAMES,
        description=_DESCRIPTIONS,
        header_may_describe=st.booleans(),
        content=st.sampled_from(_OTHER_FILES),
    )


def _saves() -> st.SearchStrategy[_Save]:
    with_a_header = _files_with_a_header()
    return st.one_of(
        with_a_header, with_a_header, _files_without_a_header(), _other_files()
    )


# Headers the example tests refused by name, kept here as the cases they were.
_ONCE_REFUSED = [
    _Save("test-slug", "desc", True, f"---\n{header}\n---\n# Hi\n")
    for header in (
        "{name: bad-flow, description: nope}",
        "  name: indented\n  description: nope",
        "name: bad-list\ndescription:\n- a\n- b",
        "? name\n: other\ndescription: nope",
        "name: broken\ndescription: has: a stray colon",
        "name: one\nname: two\ndescription: twice",
    )
]

# One header past each limit, so that each limit is tried on every run and
# not only on the runs that draw it. The test rests on these: without this
# list a save path with no size limit passes on every seed tried, and one that
# lets `?` keys through passes on most.
_PAST_A_LIMIT = [
    _Save("notes", "desc", True, f"---\nname: notes\n{line}\n---\n# Hi\n")
    for line in (
        "bulk: " + "z" * 9000,
        "? complex\n: key",
        "flow: " + "[" * 17 + "]" * 17,
        "\n".join(_nested(17)),
        "base: &base 1",
        "base: &base {a: 1}\ncopy: *base",
    )
]
# Ordinary saves that an edit has to store, one for each way a value runs
# over several lines: the edit replaces all of the value's lines. The test
# rests on these too: without this list an edit that leaves a value's
# carried-over lines behind passes on some seeds.
_EDITED = [
    _Save(
        "notes",
        "New words",
        False,
        "---\n" + "\n".join(("name: notes", *was, "license: MIT")) + "\n---\n# Hi\n",
        header=(
            ("name", ("name: notes",)),
            ("description", was),
            ("other", ("license: MIT",)),
        ),
        after_header="# Hi\n",
    )
    for was in (
        ("description: >-", "  Old words"),
        ("description: |", "  a block", "", "  of text"),
        ("description: plain words", "  carried over"),
        ('description: "quoted and', 'carried over at the margin"'),
    )
]


def _with_examples(examples: list, name: str) -> Callable[[Callable], Callable]:
    def decorate(test: Callable) -> Callable:
        for value in reversed(examples):
            test = example(**{name: value})(test)
        return test

    return decorate


# ── The property ─────────────────────────────────────────────────────────────


@pytest.mark.property("skills.saved-skill-renders")
def test_a_saved_skill_is_delivered_and_keeps_what_the_save_does_not_own() -> None:
    seen: Counter[str] = Counter()

    @settings(_many())
    @given(save=_saves())
    @_with_examples(_ONCE_REFUSED + _PAST_A_LIMIT + _EDITED, "save")
    def check(save: _Save) -> None:
        saved = _saved(save)
        if saved is None:
            assert save not in _EDITED, "an ordinary save was refused"
            seen["refused"] += 1
            return
        seen["saved"] += 1
        note(f"stored as {saved!r}")
        lines, after = _split(saved)
        unfit = _why_not_kept(lines, save.name)
        assert unfit is None, f"stored a header that {unfit}"

        # Delivery renders the stored text under the stored description.
        description = validate_skill_description(save.description)
        warning = get_skill_delivery_warning_cached(save.name, description, saved)
        assert warning is None, "saved, and then skipped at delivery"
        delivered = render_skill_markdown_cached(save.name, description, saved)
        delivered_lines, delivered_after = _split(delivered)
        assert _why_not_kept(delivered_lines, save.name) is None
        assert delivered_after == after
        if description or save.header_may_describe:
            assert delivered == saved, "delivery rewrote what the save stored"
        # Saving what was stored stores the same again.
        assert (
            _saved(_Save(save.name, save.description, save.header_may_describe, saved))
            == saved
        )

        if save.header is not None or save.content.endswith(save.after_header):
            if save.header is None and save.content in _OTHER_FILES:
                return
            seen[_check_only_its_own_lines_changed(save, saved)] += 1

    check()
    # A save that refused everything, or never edited, would pass the above.
    examples = sum(seen[outcome] for outcome in ("saved", "refused"))
    for outcome in ("saved", "refused", "as written", "edited"):
        assert seen[outcome] >= examples // 20, f"too few {outcome}: {dict(seen)}"


# ── Saves that break it today ────────────────────────────────────────────────
# Each is left out of the generated saves above, and stated here so that the
# fix turns the test green and strict mode then asks for the mark to go.


@pytest.mark.parametrize(
    ("name", "header"),
    [
        pytest.param("notes", "name: notes\ndescription:\n- a\n- b", id="over-a-list"),
        pytest.param("2001-02-30", 'name: "2001-02-30"', id="a-name-yaml-cannot-read"),
    ],
)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "A save that clears the description (an empty one sent with the "
        "save) finds the name right and no description to remove, and "
        "stores the file unedited. Delivery then writes a description into "
        "the header, and where that edit fails the skill is skipped at "
        "delivery: over a `description` that is a list at the margin the "
        "list's lines are left behind and the header no longer parses, and "
        "under a name YAML cannot read (a date with no such day) the edit "
        "itself raises. Either refusing the save or storing a header that "
        "delivers would pass. Remove this mark, and `_is_skipped_today`, "
        "once `render_skill_markdown` does one of them."
    ),
)
def test_a_skill_saved_with_its_description_cleared_is_delivered(
    name: str, header: str
) -> None:
    saved = _saved(_Save(name, "", False, f"---\n{header}\n---\n# Hi\n"))
    if saved is not None:
        assert get_skill_delivery_warning_cached(name, "", saved) is None


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "The edit in place finds `name` and `description` by the line, so a "
        "line of another key's quoted value that is carried over to the "
        "margin and reads `description: …` is rewritten as if it were the "
        "header's description: the other key's value changes and the header "
        "is left without a description of its own. Either refusing the save "
        "or keeping the other key's value would pass. Remove this mark, and "
        "the note above `_OTHER_KEYS`, once `_set_frontmatter_key_in_place` "
        "tells the two apart."
    ),
)
def test_a_line_inside_another_keys_value_is_not_taken_for_the_description() -> None:
    content = '---\nname: notes\nnote: "spans\ndescription: inside\nlines"\n---\n# Hi\n'
    saved = _saved(_Save("notes", "new", False, content))
    if saved is not None:
        lines, _ = _split(saved)
        header = yaml.compose("\n".join(lines), Loader=_YAML)
        assert _text_at(header, "note") == "spans description: inside lines"
        assert _text_at(header, "description") == "new"
