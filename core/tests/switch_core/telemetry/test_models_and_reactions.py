"""The model family a turn reports and the reaction a message got: read
against closed tables, so neither a model id nor an emoji's name is sent."""

from __future__ import annotations

import pytest

from switch_core.telemetry.catalogue import CATALOGUE
from switch_core.telemetry.models import MODEL_FAMILIES, model_family
from switch_core.telemetry.reactions import REACTIONS, reaction_of


@pytest.mark.parametrize(
    ("model_id", "family"),
    [
        ("claude-sonnet-4-5-20250929", "sonnet"),
        ("claude-opus-5-5", "opus"),
        ("claude-haiku-5-5", "haiku"),
        ("claude-fable-5-2", "fable"),
        ("gpt-5-codex", "gpt-codex"),
        ("gpt-5", "gpt-5"),
        ("o3-mini", "o-series"),
        ("gemini-2.5-pro", "gemini"),
        ("deepseek-chat", "deepseek"),
        ("our-own-finetune", "other"),
        ("", "default"),
        (None, "default"),
    ],
)
def test_a_model_id_becomes_its_family(model_id: str | None, family: str) -> None:
    assert model_family(model_id) == family
    assert family in MODEL_FAMILIES


@pytest.mark.parametrize(
    ("raw", "custom", "name", "sentiment"),
    [
        ("+1", False, "thumbsup", "positive"),
        # Teams' classic reaction types.
        ("sad", False, "cry", "negative"),
        ("surprised", False, "surprised", "neutral"),
        (":thumbsup::skin-tone-3:", False, "thumbsup", "positive"),
        ("👍🏽", False, "thumbsup", "positive"),
        ("❤️", False, "heart", "positive"),
        ("-1", False, "thumbsdown", "negative"),
        ("eyes", False, "eyes", "neutral"),
        ("partyparrot", False, "other", "unknown"),
        ("acme-logo", True, "custom", "unknown"),
    ],
)
def test_a_reaction_is_named_from_the_table(
    raw: str, custom: bool, name: str, sentiment: str
) -> None:
    reaction = reaction_of(raw, custom=custom)
    assert (reaction.name, reaction.sentiment) == (name, sentiment)


def test_the_catalogue_allows_exactly_the_tables_values() -> None:
    assert CATALOGUE["turn_ended"]["model_family"].values == frozenset(MODEL_FAMILIES)  # type: ignore[attr-defined]
    assert CATALOGUE["message_reaction"]["reaction"].values == frozenset(REACTIONS)  # type: ignore[attr-defined]
