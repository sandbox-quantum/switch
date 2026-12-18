"""The texts agents and contributors read name every provider, and tell the
ones a flag gates from the ones every server offers."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from switch_core.providers.registry import agent_providers
from switch_core.template_guide import TEMPLATE_GUIDE

_ROOT = Path(__file__).resolve().parents[4]
_SKILL = _ROOT / "console/packages/plugins/src/switch-skill/SKILL.md"
_TEMPLATES = _ROOT / "docs/TEMPLATES.md"
_PROVIDERS_DOC = _ROOT / "console/agents/integrations/providers.md"

_ALWAYS = {p.id for p in agent_providers() if p.flag is None}
_FLAGGED = {p.id for p in agent_providers() if p.flag is not None}


def _named(text: str) -> set[str]:
    ids = _ALWAYS | _FLAGGED
    return {word for word in re.findall(r"[a-z][a-z-]*", text) if word in ids}


def _between(text: str, start: str, end: str) -> str:
    assert start in text, f"{start!r} is not in the text"
    after = text.split(start, 1)[1]
    assert end in after, f"{end!r} does not follow {start!r}"
    return start + after.split(end, 1)[0]


def _split_at_experimental(passage: str) -> tuple[str, str]:
    always, sep, flagged = passage.partition("experimental")
    assert sep, (
        f"the passage does not call the flagged providers experimental:\n{passage}"
    )
    return always, flagged


def _passages() -> dict[str, str]:
    templates = _TEMPLATES.read_text()
    return {
        "template guide": _between(TEMPLATE_GUIDE, "  provider: ", "\n  machine:"),
        "skill create_agent": _between(
            _SKILL.read_text(), "`provider` (`claude`", "optionally `model`"
        ),
        "TEMPLATES.md param type": _between(templates, "| `provider` | A coding", "\n"),
        "providers.md": _between(
            _PROVIDERS_DOC.read_text(), "The supported provider IDs", "Every session"
        ),
    }


@pytest.mark.parametrize("where", sorted(_passages()))
def test_it_names_every_provider_and_which_are_experimental(where: str) -> None:
    always, flagged = _split_at_experimental(_passages()[where])
    assert _named(always) == _ALWAYS
    assert _named(flagged) == _FLAGGED


def test_the_template_docs_agent_block_names_every_provider() -> None:
    block = _between(_TEMPLATES.read_text(), "  provider:       ", "\n  machine:")
    assert _named(block) == _ALWAYS | _FLAGGED
