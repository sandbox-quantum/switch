"""Skills as pieces: what a device writes, how a piece is named, and the limits
a skill can travel to a device within.

The path rule and the digest are shared with agent-providers, which writes the
pieces and checks them: both sides read the same fixture.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, get_args

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.skill_delivery import (
    INLINE_SKILLS_NOTE_BYTES,
    SkillDeviceCode,
    build_skill_index,
    definition_skills_bytes,
    device_skill_problems,
    is_safe_piece_path,
    piece_digest,
    piece_files,
    resolve_own_skills,
    skill_list_note,
    skill_list_statuses,
    skill_pieces,
)
from switch_core.skill_limits import (
    SKILL_PIECE_MAX_BYTES,
    SkillLimits,
    get_skill_limits,
    set_skill_limits,
)

_FIXTURE: dict[str, Any] = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "console/packages/agent-providers/src/host/skill-pieces.fixture.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize(
    "case", _FIXTURE["paths"], ids=lambda case: repr(case["path"])[:40]
)
def test_a_path_is_written_exactly_when_the_device_would_write_it(
    case: dict[str, Any],
) -> None:
    # The expected answers are agent-providers' `isSafeSkillFilePath`'s.
    assert is_safe_piece_path(case["path"]) is case["safe"]


@pytest.mark.parametrize(
    "vector", _FIXTURE["digests"], ids=lambda vector: vector["skill"]["name"]
)
def test_a_piece_has_the_shared_files_and_digest(vector: dict[str, Any]) -> None:
    skill = vector["skill"]
    files = piece_files(skill)
    assert sorted(files) == sorted(vector["files"])
    assert piece_digest(skill["name"], files) == vector["digest"]


def test_the_digest_is_the_documented_listing() -> None:
    """Spelled out once, so the format is fixed by more than the code itself."""
    files = {"b.md": b"two", "SKILL.md": b"# Main\n", "a/c.md": b""}
    expected = hashlib.sha256(
        b"switch-skill-piece/1\0"
        b"my-skill\0"
        b"SKILL.md\x007\x00# Main\n"
        b"a/c.md\x000\x00"
        b"b.md\x003\x00two"
    ).hexdigest()
    assert piece_digest("my-skill", files) == expected


def test_the_transport_limit_is_the_one_agent_providers_has() -> None:
    assert _FIXTURE["limits"]["skill_piece_max_bytes"] == SKILL_PIECE_MAX_BYTES


@pytest.mark.parametrize(
    ("limits", "refused"),
    [
        (SkillLimits(), None),
        (
            SkillLimits(
                max_total_bytes=SKILL_PIECE_MAX_BYTES - 16 * 1024,
                max_skill_bytes=64 * 1024,
            ),
            None,
        ),
        (
            SkillLimits(max_total_bytes=SKILL_PIECE_MAX_BYTES - 16 * 1024 + 1),
            "SKILL_MAX_TOTAL_BYTES",
        ),
        # Own and room skills share the device's skill index, 4096 at most.
        (SkillLimits(max_skills_per_agent=65), None),
        (SkillLimits(max_skills_per_agent=16, max_room_skills_per_agent=4080), None),
        (
            SkillLimits(max_skills_per_agent=16, max_room_skills_per_agent=4081),
            "SKILL_MAX_PER_AGENT.*SKILL_MAX_ROOM_SKILLS_PER_AGENT.*4096",
        ),
        (SkillLimits(max_extra_files=64), None),
        (SkillLimits(max_extra_files=65), "SKILL_MAX_EXTRA_FILES"),
    ],
)
def test_limits_a_skill_cant_travel_with_are_refused(
    limits: SkillLimits, refused: str | None
) -> None:
    if refused is None:
        limits.validate()
    else:
        with pytest.raises(ValueError, match=refused):
            limits.validate()


_names = st.text(alphabet="abcdef", min_size=1, max_size=3)
_skills = st.lists(
    st.builds(
        lambda name, body: {"name": name, "content": body},
        _names,
        st.text(max_size=5),
    ),
    max_size=8,
)


@given(base=_skills, attached=_skills, cap=st.integers(min_value=1, max_value=6))
def test_own_skills_keep_definition_skills_first_and_say_what_the_cap_left_out(
    base: list[dict[str, Any]], attached: list[dict[str, Any]], cap: int
) -> None:
    before = get_skill_limits()
    set_skill_limits(SkillLimits(max_skills_per_agent=cap))
    try:
        own = resolve_own_skills(base, attached)
    finally:
        set_skill_limits(before)
    names = [skill["name"] for skill in own.delivered]
    assert len(names) == len(set(names))
    base_names = list(dict.fromkeys(skill["name"] for skill in base))
    # Definition skills always go, first and in order; attached ones fill up
    # to the cap, in order, and each one left out for it says so.
    assert names[: len(base_names)] == base_names
    attached_names = [
        n for n in dict.fromkeys(s["name"] for s in attached) if n not in base_names
    ]
    room = max(cap - len(base_names), 0)
    assert names[len(base_names) :] == attached_names[:room]
    assert {n for n, s in own.statuses.items() if s == "over_count"} == set(
        attached_names[room:]
    )
    assert {n for n, s in own.statuses.items() if s == "sent"} == set(names)


def test_the_index_names_each_piece_by_digest_and_size_and_marks_them_own() -> None:
    delivered = [
        {"name": "one", "content": "# One\n"},
        {"name": "two", "content": "# Two\n", "files": {"notes.md": "é"}},
    ]
    pieces = skill_pieces(delivered)
    index = build_skill_index(pieces)
    assert index == {
        "skills": [
            {"name": "one", "digest": pieces[0].digest, "bytes": 6},
            {"name": "two", "digest": pieces[1].digest, "bytes": 8},
        ],
        "own": [0, 1],
    }
    assert pieces[0].digest != pieces[1].digest


def test_a_skill_a_device_couldnt_write_is_left_out_not_raised() -> None:
    delivered = [
        {"name": "bad-name-\ud800", "content": "# Fine\n"},
        {"name": "fine", "content": "# Fine\n"},
        {"name": "bad-text", "content": "lone \udc00 surrogate"},
    ]
    assert [piece.name for piece in skill_pieces(delivered)] == ["fine"]


def test_the_device_codes_are_the_ones_a_controller_reports() -> None:
    """A controller's `skills_problem` codes (its status schema) are Core's."""
    schemas = (
        Path(__file__).resolve().parents[3]
        / "console/packages/agent-controller/src/schemas.ts"
    ).read_text(encoding="utf-8")
    block = re.search(
        r"skills_problem: z[\s\S]*?code: z\.enum\(\[([\s\S]*?)\]\)", schemas
    )
    assert block is not None
    reported = set(re.findall(r"'([a-z_]+)'", block.group(1)))
    assert reported == set(get_args(SkillDeviceCode))


def test_the_skills_list_says_what_reached_the_device() -> None:
    """A controller's report, checked as untrusted, turned into each listed
    skill's status and the one note about the agent's skills."""
    before = get_skill_limits()
    set_skill_limits(SkillLimits(max_skills_per_agent=5))
    try:
        own = resolve_own_skills(
            [{"name": "built-in", "content": "# B\n"}],
            [{"name": n} for n in ["big", "notes", "old", "plain", "spare"]],
            log=False,
        )
    finally:
        set_skill_limits(before)
    report = {
        "skills_problem": [
            {"code": "too_large", "names": ["big"]},
            {"code": "launcher_outdated", "names": ["old", 7]},
            {"code": "fetch_failed", "names": ["notes"]},
            {"code": "fetch_failed", "names": ["spare-edit"], "previous": True},
            {"code": "made_up", "names": ["plain"]},
            "not an object",
        ]
    }
    problems = device_skill_problems(report)
    statuses = skill_list_statuses(
        ["big", "notes", "old", "plain", "spare", "spare-edit"], own, problems
    )
    assert statuses == {
        "spare-edit": ("device_previous_version", "fetch_failed"),
        "big": ("device_problem", "too_large"),
        "notes": ("device_problem", "fetch_failed"),
        "old": ("device_needs_update", "launcher_outdated"),
        "plain": ("sent", None),
        "spare": ("over_count", None),
    }

    def note(entry: dict[str, Any] | None, **kw: Any) -> str | None:
        args = {"built_in": {"built-in"}, "takes_pieces": True, "inline_bytes": 0} | kw
        return skill_list_note(entry, device_skill_problems(entry), **args)

    assert note(report) is None
    too_large = {**report, "reason": "config_too_large"}
    assert note(too_large) == "config_too_large"
    # Worded by what is largest, as the device said; anything else, plainly.
    for part in ["instructions", "rooms", "skills"]:
        said = note({**too_large, "config_too_large_part": part})
        assert said == f"config_too_large_{part}"
    assert note({**too_large, "config_too_large_part": ["rooms"]}) == "config_too_large"
    assert note({"skills_problem": [{"code": "write_failed", "names": []}]}) == (
        "skills_retrying"
    )
    assert note({"skills_problem": [{"code": "unreadable", "names": []}]}) == (
        "skills_unreadable"
    )
    assert note({"skills_problem": [{"code": "check_failed", "names": []}]}) == (
        "skills_check_failed"
    )
    # A built-in skill's problem, which no Skills list shows, worded by cause.
    for code, said in [
        ("fetch_failed", "built_in_not_loaded"),
        ("too_large", "built_in_needs_update"),
        ("launcher_outdated", "built_in_needs_update"),
        ("host_outdated", "built_in_after_restart"),
    ]:
        entry = {"skills_problem": [{"code": code, "names": ["built-in"]}]}
        assert note(entry) == said
    kept = {"code": "fetch_failed", "names": ["built-in"], "previous": True}
    assert note({"skills_problem": [kept]}) == "built_in_previous_version"
    assert note(None, takes_pieces=False, inline_bytes=INLINE_SKILLS_NOTE_BYTES) is None
    assert note(
        None, takes_pieces=False, inline_bytes=INLINE_SKILLS_NOTE_BYTES + 1
    ) == ("controller_outdated")
    assert note(None, inline_bytes=10 * INLINE_SKILLS_NOTE_BYTES) is None


def test_a_definitions_skills_count_every_file_inline() -> None:
    assert definition_skills_bytes(
        [{"name": "a", "content": "ab", "files": {"x.md": "cdé"}}, {"name": "b"}]
    ) == len("ab") + len("cdé".encode())
