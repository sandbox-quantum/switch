"""What a person who may not press a card's button is told."""

from __future__ import annotations

from switch_core.card_pressers import only_they_can_answer


def test_the_refusal_names_who_may_answer() -> None:
    assert only_they_can_answer(["Elena"]) == "Only Elena can answer this card."
    assert only_they_can_answer(["Elena", "Marcus"]) == (
        "Only Elena or Marcus can answer this card."
    )
    assert (
        only_they_can_answer(["A", "B", "C"]) == "Only A, B or C can answer this card."
    )


def test_a_long_list_is_cut_to_five_names() -> None:
    names = [f"p{i}" for i in range(8)]

    assert only_they_can_answer(names) == (
        "Only p0, p1, p2, p3, p4 or 3 more can answer this card."
    )
