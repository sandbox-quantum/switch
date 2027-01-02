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
    # Read as an agent reads the file, with the line break after the last
    # line: a `|` name there ends with one.
    root = yaml.compose(header + "\n", Loader=_YAML)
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
    written = yaml.compose("\n".join(_as_written(save)) + "\n", Loader=_YAML)
    return (_text_at(written, "description") or "").strip() or save.name


def _check_only_its_own_lines_changed(save: _Save, saved: str) -> str:
    """Hold a stored file against the generated one it came from. Returns
    which way it was stored: "as written" or "edited"."""
    lines, after = _split(saved)
    header = yaml.compose("\n".join(lines) + "\n", Loader=_YAML)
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
            (f"{key}: |", f"  {wanted}"),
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
        # Carried over to a line that starts like a comment, and is not one.
        (f'{key}: "quoted and', '#carried over"'),
        (f"{key}: 'single quoted and", "#carried over'"),
        # The same one level down, as the last item of a list.
        (f"{key}:", "  - |", "    a block", "    # not a comment"),
        (f"{key}:", '  - "quoted and', '#carried over"'),
        (f"{key}:", "  nested: 1", "  # with a comment", f"  {key}: inner"),
        (f"{key}:", *_LIST_AT_THE_MARGIN),
        (f"{key}: [a list,", "  carried over]"),
        (f"{key}: [a list,", "  carried over", "]"),
        # Its text indented by its indicator, not by its first line.
        (f"{key}: |2", "    deeper first", "  # a heading, not a comment"),
        (f"{key}: !!str |2", "    deeper first", "  # a heading, not a comment"),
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
    ('carried-quote: "over', "name: not-the-name", 'description: nor this"'),
    ("carried-flow: [a,", "description: inside]"),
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
# What a header may end with: a blank line, alone or as the last line a `|+`
# value keeps.
_ENDINGS: list[Entry] = [
    ("other", ("",)),
    ("other", ("keeps: |+", "  its blank lines", "")),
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


def _takes_the_next_list(entries: list[Entry], at: int) -> bool:
    """Whether the name or description at `at` opens with a key that has
    nothing after it, and the next entry that is not a comment or a gap is a
    `- ` line, which YAML reads as that key's."""
    what, lines = entries[at]
    if what == "other" or not lines[0].split("#")[0].rstrip().endswith(":"):
        return False
    for _, following in entries[at + 1 :]:
        if all(not line.strip() or line.startswith("#") for line in following):
            continue
        return following[0].startswith("-")
    return False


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
    ordered = list(draw(st.permutations(entries)))
    # A line starting `- ` after a key with nothing after it on its line, or
    # after that key's list, with only comments and blank lines between, is
    # part of the list, not a line of its own, so where the key is the name
    # or the description the save replaces it. Which entry such a line
    # belongs to is what the checks below are told, so that order is not
    # drawn.
    assume(not any(_takes_the_next_list(ordered, at) for at in range(len(ordered))))
    return ordered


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
    name, description, header_may_describe = about

    # A header of nothing but blank lines is an empty header: there is no
    # line of it to keep.
    if all(written == ("",) for _, written in entries):
        entries = []
    # A header that ends in a blank line, drawn on purpose: an edit has to
    # keep that last line, and a `|+` value there holds it as its own text.
    elif not draw(st.integers(0, 2)):
        entries.append(draw(st.sampled_from(_ENDINGS)))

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
# (The list one is saved now: the save replaces the list.)
_ONCE_REFUSED = [
    _Save(
        "test-slug",
        "desc",
        True,
        f"---\n{header}\n---\n# Hi\n",
        after_header="# Hi\n",
    )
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
def _header_short_of_the_limit_by(
    short: int, described: str = "", name: str = "notes"
) -> str:
    """A file whose header, `name: <name>`, the `described` line if any and a
    filler line, is `short` bytes under the header limit."""
    lines = f"name: {name}\n{described}\n" if described else f"name: {name}\n"
    room = get_skill_limits().max_frontmatter_bytes - len(f"{lines}filler: ")
    return f"---\n{lines}filler: {'y' * (room - short)}\n---\n\n# Hi\n"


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


# A save that clears the description, of a header without one and of one
# whose description is empty, with the header a byte or a few and some tens of
# bytes under its limit: delivery writes the name in as the description, so
# what is saved has to have room for it.
def _cleared_near_the_limit(short: int, described: str, name: str = "notes") -> _Save:
    content = _header_short_of_the_limit_by(short, described, name)
    lines = content.split("\n")[1:-4]
    header: tuple[Entry, ...] = (("name", (lines[0],)),)
    if described:
        header += (("description", (lines[1],)),)
    return _Save(
        name,
        "",
        False,
        content,
        header=(*header, ("other", (lines[-1],))),
        after_header="# Hi\n",
    )


_PAST_A_LIMIT += [
    _cleared_near_the_limit(short, described)
    for short in (1, 5, 40)
    for described in ("", 'description: ""')
]
# Delivery writes the name line again too, and `a---b` comes out five bytes
# longer (quoted, its third dash escaped): 26 bytes under is too near the limit
# for the name and the description both, 30 is not.
_PAST_A_LIMIT += [_cleared_near_the_limit(short, "", "a---b") for short in (26, 30)]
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
        ('description: "quoted and', '#carried over, not a comment"'),
        ("description:", "  - |", "    a block", "    # not a comment"),
        ("description:", '  - "quoted and', '#carried over"'),
        ("description: [a list,", "  carried over", "]"),
        ("description: |2", "    deeper first", "  # a heading"),
        ("description: >2", "    deeper first", "  # a heading"),
        ("description: |2-", "    deeper first", "  # a heading"),
        ("description: !!str |2", "    deeper first", "  # a heading"),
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
    pinned = _ONCE_REFUSED + _PAST_A_LIMIT + _EDITED

    @settings(_many())
    @given(save=_saves())
    @_with_examples(pinned, "save")
    def check(save: _Save) -> None:
        # Only what the generator made is counted: a pinned save is there on
        # every run, so it says nothing about the generator.
        counted = seen if save not in pinned else Counter()
        saved = _saved(save)
        if saved is None:
            assert save not in _EDITED, "an ordinary save was refused"
            counted["refused"] += 1
            return
        counted["saved"] += 1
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
            outcome = _check_only_its_own_lines_changed(save, saved)
            counted[outcome] += 1
            if outcome == "edited" and save.header and save.header[-1] in _ENDINGS:
                counted["edited, ending in a blank line"] += 1

    check()
    # A save that refused everything, or never edited, would pass the above.
    # A header saved as written is the rare outcome, as few as 1 example in 16,
    # so its floor is lower than the others'.
    examples = sum(seen[outcome] for outcome in ("saved", "refused"))
    one_in = {
        "saved": 20,
        "refused": 20,
        "as written": 40,
        "edited": 20,
        "edited, ending in a blank line": 40,
    }
    for outcome, share in one_in.items():
        floor = max(1, examples // share)
        assert seen[outcome] >= floor, f"too few {outcome}: {dict(seen)}"


# ── Saves that broke it ──────────────────────────────────────────────────────
# Each was found by the property above and fixed; stated here as well so the
# shape that broke is tried on every run, not only when it is drawn.


@pytest.mark.parametrize(
    ("name", "header", "stored"),
    [
        # Over a description that is a list at the margin: the save replaces
        # the whole list.
        pytest.param(
            "notes",
            "name: notes\ndescription:\n- a\n- b",
            ["name: notes", 'description: ""'],
            id="over-a-list",
        ),
        # A name YAML would read as a date with no such day, in a header with
        # no description: the save leaves it as it is, and delivery quotes the
        # name when it writes a description in.
        pytest.param(
            "2001-02-30",
            'name: "2001-02-30"',
            ['name: "2001-02-30"'],
            id="a-name-yaml-cannot-read",
        ),
    ],
)
def test_a_skill_saved_with_its_description_cleared_is_delivered(
    name: str, header: str, stored: list[str]
) -> None:
    saved = _saved(_Save(name, "", False, f"---\n{header}\n---\n# Hi\n"))
    assert saved is not None
    assert get_skill_delivery_warning_cached(name, "", saved) is None
    lines, _ = _split(saved)
    assert lines == stored


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_value_that_keeps_its_last_blank_line_keeps_it_through_an_edit(
    newline: str,
) -> None:
    """A `|+` value keeps the blank lines after its text. At the end of the
    header, the last of them is the header's own last line, and an edit
    writing the description once dropped it."""
    header = ["name: notes", "notes: |+", "  kept", ""]
    content = "---" + newline + newline.join(header) + newline + "---" + newline
    saved = _saved(_Save("notes", "new", False, content + "# Hi" + newline))
    assert saved is not None
    lines, _ = _split(saved)
    assert lines == ["name: notes", "description: new", *header[1:]]


def test_a_name_written_as_a_block_at_the_end_of_the_header_is_rewritten() -> None:
    """`name: |` with the name on the line below reads as the name and a line
    break, as the file is read, so the save writes the name line again
    rather than keep it as a match."""
    content = "---\ndescription: d\nname: |\n  notes\n---\n# Hi\n"
    saved = _saved(_Save("notes", "d", True, content))
    assert saved is not None
    lines, _ = _split(saved)
    assert lines == ["description: d", "name: notes"]


def test_clearing_the_description_of_a_header_without_one_changes_nothing() -> None:
    """A header with no `description` line already says nothing, so a save
    that clears the description stores the file as it was, even within a
    line of the file limit, and the skill is delivered."""
    near_the_file_limit = "---\nname: notes\n---\n\n"
    near_the_file_limit += "x" * (
        get_skill_limits().max_skill_bytes - len(near_the_file_limit) - 5
    )
    with_room_for_a_description = _header_short_of_the_limit_by(40)
    for content in (near_the_file_limit, with_room_for_a_description):
        assert _saved(_Save("notes", "", False, content)) == content
        assert get_skill_delivery_warning_cached("notes", "", content) is None


@pytest.mark.parametrize(
    ("described", "short", "name"),
    [
        ("", 1, "notes"),
        ('description: ""', 1, "notes"),
        # The save itself writes `description: ""` over a bare key, three
        # bytes more, so this header has room for that and not for the name.
        ("description:", 4, "notes"),
        # Delivery writes `a---b` quoted with a dash escaped, five bytes more
        # than the name line as written.
        ("", 26, "a---b"),
    ],
)
def test_clearing_the_description_is_refused_where_delivery_could_not_add_one(
    described: str, short: int, name: str
) -> None:
    """Delivery writes `description: <name>` into a header whose description
    is missing or empty. A header too near its limit to hold that line is
    refused at the save, saying why, as it would otherwise be saved and then
    skipped at delivery."""
    content = _header_short_of_the_limit_by(short, described, name)
    with pytest.raises(ValueError, match="with room for the description line agents"):
        render_skill_markdown(name, "", content, fallback_to_frontmatter=False)


# Another key's value carried over to the margin, with a line there that
# reads as the description: the save once rewrote that line as its own.
_CARRIED_TO_THE_MARGIN = [
    ('note: "spans', "description: inside", 'lines"'),
    ("note: 'spans", "description: inside", "lines'"),
    ("tags: [a,", "description: inside]"),
    ("map: {a: 1,", "description: inside}"),
]


@pytest.mark.parametrize("other", _CARRIED_TO_THE_MARGIN)
def test_a_line_inside_another_keys_value_is_not_taken_for_the_description(
    other: tuple[str, ...],
) -> None:
    content = "---\n" + "\n".join(("name: notes", *other)) + "\n---\n# Hi\n"
    saved = _saved(_Save("notes", "new", False, content))
    assert saved is not None
    lines, _ = _split(saved)
    assert lines == ["name: notes", "description: new", *other]


def test_comments_after_a_list_value_stay_when_the_value_is_replaced() -> None:
    header = ("name: notes", "description:", "  - a", "# after", "  # after too")
    content = "---\n" + "\n".join((*header, "license: MIT")) + "\n---\n# Hi\n"
    saved = _saved(_Save("notes", "new", False, content))
    assert saved is not None
    lines, _ = _split(saved)
    assert lines == ["name: notes", "description: new", "# after", "  # after too"] + [
        "license: MIT"
    ]
