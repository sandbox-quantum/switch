"""A file path a skill accepts is one every computer can hold, and no two in a
skill name the same file (`skills.accepted-paths-are-safe`).

Skills are written to disk on whatever machine an agent runs on, so a path
that is fine on Linux and a device name on Windows, or two paths that are one
file on a Mac, lose or overwrite a file there. What "safe" means is written
out below, apart from the validator, and the validator is held to it on
generated paths: ordinary names mixed with dots, both separators, Windows
device names, trailing dots and spaces, control and invisible characters,
letters that fold or compose into others, and segments at the length limits.

Pure functions, so each property runs many more examples than a machine.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Callable

import hypothesis.strategies as st
import pytest
from hypothesis import example, given, note, settings

from switch_core.skill_validation import (
    ALLOWED_SKILL_EXTENSIONLESS_NAMES,
    ALLOWED_SKILL_FILE_EXTENSIONS,
    normalize_skill_file_path,
    validate_skill_files,
)


def _many() -> settings:
    """The profile's examples, twenty times over: each is microseconds."""
    current = settings()
    return settings(current, max_examples=current.max_examples * 20)


# ── What safe means ──────────────────────────────────────────────────────────

_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{port}{number}" for port in ("COM", "LPT") for number in range(1, 10)
}
_WINDOWS_REFUSES = set('<>:"|?*\\') | {chr(code) for code in range(32)}
# Not text (control, surrogate), or text that hides or reorders what is shown
# (format characters such as the right-to-left override; line separators).
_NOT_SHOWN_AS_WRITTEN = {"Cc", "Cf", "Cs", "Zl", "Zp"}


def _why_outside_the_skill(path: str) -> str | None:
    """Why `path` could name something outside the skill's own folder, or
    None. This much holds for every path a skill keeps, old or new."""
    if not path:
        return "is empty"
    if path.startswith("/"):
        return "is absolute"
    if "\\" in path:
        return "has a backslash, a separator on Windows"
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            return f"has the segment {segment!r}"
        for character in segment:
            if unicodedata.category(character) in _NOT_SHOWN_AS_WRITTEN:
                return f"has {character!r}, which is not shown as written"
    return None


def _why_unsafe(path: str) -> str | None:
    """Why `path` is not a new file every computer can hold, or None."""
    outside = _why_outside_the_skill(path)
    if outside:
        return outside
    if len(path.encode()) > 512:
        return "is longer than 512 bytes"
    segments = path.split("/")
    for segment in segments:
        if len(segment.encode()) > 255:
            return f"has a segment longer than 255 bytes: {segment[:20]!r}…"
        if segment.startswith("."):
            return f"has the hidden segment {segment!r}"
        if _WINDOWS_REFUSES & set(segment):
            return f"has a character Windows refuses in {segment!r}"
        if segment[-1] in ". ":
            return f"has {segment!r}, whose last character Windows drops"
        if segment.partition(".")[0].upper() in _WINDOWS_DEVICES:
            return f"has {segment!r}, a device on Windows"
    if segments[0].casefold() == "skill.md":
        return "is the skill's own SKILL.md, or a folder in its place"
    name = segments[-1]
    stem, dot, extension = name.rpartition(".")
    allowed = (
        f".{extension.lower()}" in ALLOWED_SKILL_FILE_EXTENSIONS
        if dot
        else name.upper() in ALLOWED_SKILL_EXTENSIONLESS_NAMES
    )
    if not allowed:
        return f"ends in {name!r}, not a text or script file"
    return None


def _one_file(path: str) -> str:
    """What `path` is to a file system that ignores capitals (Windows, macOS)
    and how accents are composed (macOS): Unicode's canonical caseless match,
    so `é` typed as one character or two, `Guide` and `guide`, and `straße`
    and `STRASSE` each come to one string."""
    decomposed = unicodedata.normalize("NFD", path)
    return unicodedata.normalize("NFD", decomposed.casefold())


def _why_two_are_one(paths: list[str]) -> str | None:
    """Why two of `paths` cannot both be written to one folder, or None."""
    files: dict[str, str] = {}
    for path in paths:
        key = _one_file(path)
        if key in files:
            return f"{files[key]!r} and {path!r} are one file"
        files[key] = path
    for path in paths:
        segments = _one_file(path).split("/")
        for depth in range(1, len(segments)):
            folder = "/".join(segments[:depth])
            if folder in files:
                return f"{files[folder]!r} is a file and a folder of {path!r}"
    return None


# ── Paths ────────────────────────────────────────────────────────────────────

_STEMS = st.sampled_from(
    ["guide", "references", "scripts", "Read Me", "data-2", "x_y", "a", "notes"]
)
_KEPT_EXTENSIONS = st.sampled_from(
    [".md", ".MD", ".txt", ".json", ".yaml", ".sh", ".py", ".Ps1", ".tar.md"]
)
_BARE_NAMES = st.sampled_from(["README", "LICENSE", "readme", "Changelog"])
_ORDINARY_FILE = st.one_of(
    st.builds(str.__add__, _STEMS, _KEPT_EXTENSIONS), _BARE_NAMES
)
# Letters with another spelling: composed or not, or folding to other letters.
_LETTERS = st.sampled_from(
    [
        "café",
        unicodedata.normalize("NFD", "café"),
        "straße",
        "STRASSE",
        "ﬁle",
        "FILE",
        "\u212b",  # ångström sign: composes to Å
        "Å",
        "\u212a",  # kelvin sign: folds to k
        "ı",
        "İ",
        "ǅ",
        "ſ",
    ]
)
_DEVICES = st.sampled_from(
    ["CON", "con", "Prn", "AUX", "nul", "COM1", "com9", "LPT1", "lpt9"]
)
# Near a device name and not one.
_NOT_DEVICES = st.sampled_from(["CONSOLE", "null", "COM10", "lpt", "auxiliary"])
_DOTS = st.sampled_from([".", "..", "...", ".env", ".github", ".hidden.md"])
_REFUSED_CHARACTERS = st.sampled_from(
    [
        *'<>:"|?*\\',
        "\x00",
        "\x01",
        "\t",
        "\n",
        "\x1f",
        "\x7f",
        "\u202e",  # right-to-left override
        "\u200b",  # zero width space
        "\u2028",  # line separator
        "\ufeff",
        "\ud800",  # half of a surrogate pair
    ]
)
_OTHER_EXTENSIONS = st.sampled_from(
    [".html", ".svg", ".png", ".css", ".exe", ".md.exe", ".md ", ".md.", ""]
)
# At the limits: 255 bytes to a segment, 512 to a path. `é` is two bytes, so
# some of these are under the limit in characters and over it in bytes.
_LONG = st.one_of(
    st.integers(min_value=250, max_value=258).map(lambda size: "a" * (size - 3)),
    st.integers(min_value=124, max_value=129).map(lambda size: "é" * size),
    st.just("b" * 180),
)
_MAIN_FILE = st.sampled_from(["SKILL.md", "skill.md", "Skill.MD", "ſkill.md"])


@st.composite
def _segments(draw: st.DrawFn) -> str:
    kind = draw(
        st.sampled_from(
            ["ordinary"] * 6
            + ["letters", "letters", "device", "not-device", "dots", "refused"]
            + ["other-extension", "long", "main", "anything"]
        )
    )
    if kind == "ordinary":
        return draw(st.one_of(_ORDINARY_FILE, _STEMS))
    if kind == "letters":
        return draw(_LETTERS) + draw(_KEPT_EXTENSIONS)
    if kind == "device":
        return draw(_DEVICES) + draw(st.one_of(_KEPT_EXTENSIONS, st.just("")))
    if kind == "not-device":
        return draw(_NOT_DEVICES) + draw(_KEPT_EXTENSIONS)
    if kind == "dots":
        return draw(_DOTS)
    if kind == "refused":
        stem = draw(_STEMS)
        at = draw(st.integers(min_value=0, max_value=len(stem)))
        return stem[:at] + draw(_REFUSED_CHARACTERS) + stem[at:] + ".md"
    if kind == "other-extension":
        return draw(_STEMS) + draw(_OTHER_EXTENSIONS)
    if kind == "long":
        return draw(_LONG) + draw(_KEPT_EXTENSIONS)
    if kind == "main":
        return draw(_MAIN_FILE)
    return draw(st.text(max_size=8)) + draw(_KEPT_EXTENSIONS)


_SEPARATORS = st.sampled_from(["/"] * 8 + ["\\", "//", "/./", "/../"])
_STARTS = st.sampled_from([""] * 10 + ["/", "./", "../", "//", "C:", "C:\\", "~/"])
_ENDS = st.sampled_from([""] * 10 + ["/", "/.", " ", "."])


@st.composite
def _paths(draw: st.DrawFn) -> str:
    """A path as a person, a zip or an agent might send it."""
    segments = draw(st.lists(_segments(), min_size=1, max_size=4))
    path = segments[0]
    for segment in segments[1:]:
        path += draw(_SEPARATORS) + segment
    return draw(_STARTS) + path + draw(_ENDS)


@st.composite
def _ordinary_paths(draw: st.DrawFn) -> str:
    """A path nobody should be refused: ordinary folders, then a text or
    script file."""
    folders = draw(st.lists(_STEMS, max_size=3))
    return "/".join([*folders, draw(_ORDINARY_FILE)])


def _as_a_folder(path: str) -> str:
    return f"{path}/inside.md"


def _dotless(path: str) -> str:
    return path.replace("i", "ı")


# The same file by another spelling, or a file where the other has a folder.
_RESPELLINGS: list[Callable[[str], str]] = [
    str.upper,
    str.lower,
    str.casefold,
    str.swapcase,
    str.title,
    lambda path: unicodedata.normalize("NFC", path),
    lambda path: unicodedata.normalize("NFD", path),
    lambda path: path.replace("ss", "ß"),
    lambda path: path.replace("k", "\u212a"),
    _as_a_folder,
    _dotless,  # not the same file: `ı` folds to itself
]


@st.composite
def _file_sets(draw: st.DrawFn) -> tuple[list[str], list[str]]:
    """The paths of one skill's files, some of them respellings of others,
    and which of them the skill had already."""
    paths = draw(
        st.lists(
            st.one_of(
                _ordinary_paths(),
                _ordinary_paths(),
                _segments().map(lambda name: f"docs/{name}"),
                _paths(),
            ),
            min_size=1,
            max_size=5,
        )
    )
    for path in list(paths):
        for respell in draw(st.lists(st.sampled_from(_RESPELLINGS), max_size=2)):
            paths.append(respell(path))
    already_there = draw(st.lists(st.sampled_from(paths), max_size=2, unique=True))
    return draw(st.permutations(paths)), already_there


def _accepted(path: str) -> str | None:
    try:
        return normalize_skill_file_path(path)
    except ValueError:
        return None


# ── The properties ───────────────────────────────────────────────────────────

# Refused by name in `test_skill_import.py` before this property; kept here so
# every run tries them.
_ONCE_REFUSED_BY_NAME = [
    "page.html",
    "icon.svg",
    "photo.png",
    "style.css",
    ".env.example",
    ".github/ci.yml",
    "CON.txt",
    "aux.md",
    "bad?.md",
    "trailing.md ",
    "dir /a.md",
    "dir/end.",
    "skill.md",
    "SKILL.md/x.md",
    "skill.md/nested/a.txt",
    "../escape.md",
    # Not from there: short enough counted in letters, too long in bytes.
    "é" * 127 + ".md",
]
_ONCE_ACCEPTED_BY_NAME = [
    "references/steps.md",
    "LICENSE",
    "README",
    "data/sample.json",
    "schema/api.graphql",
    "scripts/run.sh",
    "scripts/check.py",
    "scripts/build.js",
    "scripts/setup.ps1",
]
_ONCE_REFUSED_TOGETHER: list[tuple[list[str], list[str]]] = [
    (["Guide.md", "guide.md"], []),
    (["café.md", unicodedata.normalize("NFD", "café.md")], []),
    (["straße.md", "STRASSE.md"], []),
    (["README", "README/sub.md"], []),
]


def _with_examples(examples: list, name: str) -> Callable[[Callable], Callable]:
    def decorate(test: Callable) -> Callable:
        for value in reversed(examples):
            test = example(**{name: value})(test)
        return test

    return decorate


@pytest.mark.property("skills.accepted-paths-are-safe")
def test_an_accepted_path_is_one_every_computer_can_hold() -> None:
    seen: Counter[str] = Counter()

    @settings(_many())
    @given(path=_paths())
    @_with_examples(_ONCE_REFUSED_BY_NAME, "path")
    def check(path: str) -> None:
        accepted = _accepted(path)
        # Only what the generator made is counted: a pinned path is there on
        # every run, so it says nothing about the generator.
        if path not in _ONCE_REFUSED_BY_NAME:
            seen["accepted" if accepted is not None else "refused"] += 1
        if accepted is None:
            return
        note(f"accepted as {accepted!r}")
        unsafe = _why_unsafe(accepted)
        assert unsafe is None, f"accepted a path that {unsafe}"
        # It is the path that was sent, less what a file system ignores, and
        # sending it again changes nothing.
        assert accepted.split("/") == [
            segment for segment in path.split("/") if segment not in ("", ".")
        ]
        assert _accepted(accepted) == accepted

    check()
    # A validator that refused everything would pass the above.
    floor = max(1, sum(seen.values()) // 20)
    assert seen["accepted"] >= floor, f"too few accepted: {dict(seen)}"
    assert seen["refused"] >= floor, f"too few refused: {dict(seen)}"


@pytest.mark.property("skills.accepted-paths-are-safe")
@settings(_many())
@given(path=_ordinary_paths())
@_with_examples(_ONCE_ACCEPTED_BY_NAME, "path")
def test_an_ordinary_path_is_accepted_as_written(path: str) -> None:
    assert _why_unsafe(path) is None, "the generator made an unsafe path"
    assert normalize_skill_file_path(path) == path
    assert validate_skill_files({path: "text"}) == {path: "text"}


@pytest.mark.property("skills.accepted-paths-are-safe")
def test_a_skill_never_holds_two_names_for_one_file() -> None:
    """Through the door every save uses, with some files there already: a
    file a skill had before the rules were tightened may keep its name, and
    still cannot leave the skill's folder or share a name."""
    seen: Counter[str] = Counter()

    @settings(_many())
    @given(skill=_file_sets())
    @_with_examples(_ONCE_REFUSED_TOGETHER, "skill")
    def check(skill: tuple[list[str], list[str]]) -> None:
        paths, already_there = skill[0], set(skill[1])
        # Only what the generator made is counted, as above.
        counted = seen if skill not in _ONCE_REFUSED_TOGETHER else Counter()
        files = {path: "text" for path in paths}
        try:
            accepted = validate_skill_files(files, allowed_existing_paths=already_there)
        except ValueError:
            counted["refused"] += 1
            return
        assert accepted is not None
        counted["accepted"] += 1
        counted["accepted with a kept file"] += bool(already_there & set(accepted))
        note(f"accepted as {sorted(accepted)}, kept {sorted(already_there)}")
        for path in accepted:
            if path in already_there:
                outside = _why_outside_the_skill(path)
                assert outside is None, f"kept a path that {outside}"
            else:
                unsafe = _why_unsafe(path)
                assert unsafe is None, f"accepted a path that {unsafe}"
        assert len(accepted) == len(files), "two paths were stored as one"
        clash = _why_two_are_one(list(accepted))
        assert clash is None, f"accepted together: {clash}"

    check()
    # A set accepted beside a kept file is the rare outcome, as few as 1
    # example in 12.5, so its floor is lower than the others'.
    examples = sum(seen[outcome] for outcome in ("accepted", "refused"))
    one_in = {"accepted": 20, "refused": 20, "accepted with a kept file": 40}
    for outcome, share in one_in.items():
        floor = max(1, examples // share)
        assert seen[outcome] >= floor, f"too few {outcome}: {dict(seen)}"
