"""The label a renamed agent carries when nobody said what it should be."""

from __future__ import annotations

import pytest

from switch_core.agent_display_name import label_after_rename, label_from_name


@pytest.mark.parametrize(
    "name,label",
    [
        ("notes-helper", "Notes Helper"),
        ("release_captain.v2", "Release Captain V2"),
        ("a--b", "A B"),
        ("solo", "Solo"),
    ],
)
def test_a_name_written_out(name: str, label: str) -> None:
    assert label_from_name(name) == label


@pytest.mark.parametrize(
    "label,expected",
    [
        pytest.param(
            "Notes Taker", "Meeting Scribe", id="the-old-name-follows-the-new-one"
        ),
        pytest.param("Scribe", "Scribe", id="a-chosen-label-is-kept"),
        pytest.param(None, None, id="no-label-stays-none"),
    ],
)
def test_a_label_after_rename(label: str | None, expected: str | None) -> None:
    assert label_after_rename(label, "notes-taker", "meeting-scribe") == expected
