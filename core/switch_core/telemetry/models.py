"""Which family of model a turn ran, for telemetry: never the model's id.

A provider names the model it ran with an id (`claude-sonnet-4-5-20250929`,
`gpt-5-codex`, `gemini-2.5-pro`), and an id is free text a provider can put
anything in. So the id is read here, against a table of the families Switch
knows, and only the family goes on the wire. An id this table does not know
is `other`; no id at all (the agent ran its provider's default, which the
provider does not name) is `default`; and `unknown` is no record of which
model ran, which only a caller that could not find out reports.

The table is matched in order, by substring of the lower-cased id, so the
more specific entries come first: `gpt-5-codex` before `gpt-5`.
"""

from __future__ import annotations

# (substring, family), first match wins.
_FAMILIES: tuple[tuple[str, str], ...] = (
    ("fable", "fable"),
    ("opus", "opus"),
    ("sonnet", "sonnet"),
    ("haiku", "haiku"),
    ("codex", "gpt-codex"),
    ("gpt-5", "gpt-5"),
    ("gpt-4", "gpt-4"),
    ("o4-", "o-series"),
    ("o3", "o-series"),
    ("o1", "o-series"),
    ("gemini", "gemini"),
    ("deepseek", "deepseek"),
    ("qwen", "qwen"),
    ("kimi", "kimi"),
    ("glm", "glm"),
    ("grok", "grok"),
    ("mistral", "mistral"),
    ("devstral", "mistral"),
    ("codestral", "mistral"),
    ("llama", "llama"),
)

# The family of a model Switch has no record of: an approval on a session
# whose turn has not ended in this process, for an agent Switch does not
# manage. Never what `model_family` returns.
UNKNOWN_FAMILY = "unknown"

MODEL_FAMILIES: tuple[str, ...] = (
    *dict.fromkeys(family for _, family in _FAMILIES),
    "default",
    "other",
    UNKNOWN_FAMILY,
)


def model_family(model_id: str | None) -> str:
    """The family `model_id` belongs to: `default` for none, `other` for an
    id no entry matches."""
    if model_id is None or not model_id.strip():
        return "default"
    lowered = model_id.strip().lower()
    for fragment, family in _FAMILIES:
        if fragment in lowered:
            return family
    return "other"
