"""Opt-in deterministic room triggers: URL patterns and emoji reactions.

Unlike workspace auto-route (which asks an LLM decision service on every
untagged message), room triggers match deterministically with zero extra LLM
calls and work on every workspace, even in `mentions_only` rooms:

- **URL pattern trigger (`url_pattern`)**: wakes a named agent when a person
  posts a message containing a URL matching an audited built-in pattern
  (e.g., `github_pr` for GitHub pull request links). Arbitrary user regexes
  are intentionally disallowed to prevent ReDoS.
- **Reaction trigger (`reaction`)**: wakes a named agent when a person adds
  an opted-in emoji reaction (`eyes`, `stop`, `thread`, `check`, ...) to a
  message in the bridged channel.

Triggers live under `room.metadata["triggers"]`:

    {
        "url_patterns": [{"agent_id": "...", "pattern": "github_pr"}],
        "reactions": [{"agent_id": "...", "emojis": ["eyes", "stop", "thread"]}],
    }

Rooms without `metadata["triggers"]` are completely unaffected.
"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from switch_core.telemetry.reactions import reaction_of

logger = logging.getLogger(__name__)

ROOM_TRIGGERS_KEY = "triggers"
REACTION_TRIGGER_MARKER = "switch_reaction_trigger"

# Audited built-in URL patterns (linear-time regexes; no arbitrary user regexes).
NAMED_URL_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "github_pr": re.compile(
        r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)\b"
    ),
}

# Additional workflow emojis beyond telemetry's default table.
_EXTRA_EMOJI_SHORT: Mapping[str, str] = {
    "stop": "stop",
    "octagonal_sign": "stop",
    "stop_sign": "stop",
    "hand": "stop",
    "raised_hand": "stop",
    "thread": "thread",
    "spool": "thread",
    "speech_balloon": "thread",
}
_EXTRA_EMOJI_CHAR: Mapping[str, str] = {
    "🛑": "stop",
    "✋": "stop",
    "🧵": "thread",
    "💬": "thread",
}
_EMOJI_MODIFIERS = (
    "\ufe0f",
    "\ufe0e",
    "\U0001f3fb",
    "\U0001f3fc",
    "\U0001f3fd",
    "\U0001f3fe",
    "\U0001f3ff",
)


class UrlPatternTrigger(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent_id: str
    pattern: str


class ReactionTrigger(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent_id: str
    emojis: tuple[str, ...] = Field(default_factory=tuple)
    on_remove: bool = False


class RoomTriggers(BaseModel):
    model_config = ConfigDict(frozen=True)

    url_patterns: tuple[UrlPatternTrigger, ...] = Field(default_factory=tuple)
    reactions: tuple[ReactionTrigger, ...] = Field(default_factory=tuple)

    @property
    def empty(self) -> bool:
        return not self.url_patterns and not self.reactions


EMPTY_TRIGGERS = RoomTriggers()


def normalize_trigger_emoji(raw: str, *, custom: bool = False) -> str:
    """Normalize a platform reaction name or emoji character for trigger
    matching. Wraps `telemetry.reactions.reaction_of` and adds workflow
    emojis (`stop`, `thread`)."""
    if custom:
        return "custom"
    base = reaction_of(raw, custom=False)
    if base.name != "other":
        return base.name
    text = raw.strip()
    short = text.strip(":").split("::", 1)[0].lower()
    if short in _EXTRA_EMOJI_SHORT:
        return _EXTRA_EMOJI_SHORT[short]
    char = text
    for mod in _EMOJI_MODIFIERS:
        char = char.replace(mod, "")
    for candidate in (text, char):
        if candidate in _EXTRA_EMOJI_CHAR:
            return _EXTRA_EMOJI_CHAR[candidate]
    return "other"


def extract_github_prs(body: str) -> list[tuple[str, int]]:
    """Return deduplicated `(owner/repo, pr_number)` pairs found in `body`."""
    pattern = NAMED_URL_PATTERNS["github_pr"]
    seen: set[tuple[str, int]] = set()
    found: list[tuple[str, int]] = []
    for match in pattern.finditer(body):
        repo = match.group(1)
        number = int(match.group(2))
        key = (repo, number)
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


def room_triggers_in(metadata: Mapping[str, Any] | None) -> RoomTriggers:
    """Parse `metadata["triggers"]` into `RoomTriggers`. Unknown or malformed
    entries are ignored with a warning so rolling deploys never break routing."""
    if not metadata:
        return EMPTY_TRIGGERS
    raw = metadata.get(ROOM_TRIGGERS_KEY)
    if not isinstance(raw, Mapping):
        return EMPTY_TRIGGERS

    url_patterns: list[UrlPatternTrigger] = []
    raw_urls = raw.get("url_patterns")
    if isinstance(raw_urls, list):
        for entry in raw_urls:
            if not isinstance(entry, Mapping):
                continue
            agent_id = entry.get("agent_id")
            pattern = entry.get("pattern")
            if (
                isinstance(agent_id, str)
                and agent_id.strip()
                and isinstance(pattern, str)
                and pattern in NAMED_URL_PATTERNS
            ):
                url_patterns.append(
                    UrlPatternTrigger(agent_id=agent_id.strip(), pattern=pattern)
                )
            else:
                logger.warning(
                    "Ignoring unknown or invalid url_pattern trigger: %r", entry
                )

    reactions: list[ReactionTrigger] = []
    raw_reactions = raw.get("reactions")
    if isinstance(raw_reactions, list):
        for entry in raw_reactions:
            if not isinstance(entry, Mapping):
                continue
            agent_id = entry.get("agent_id")
            raw_emojis = entry.get("emojis")
            on_remove = bool(entry.get("on_remove", False))
            if (
                isinstance(agent_id, str)
                and agent_id.strip()
                and isinstance(raw_emojis, list)
            ):
                emojis = tuple(
                    dict.fromkeys(
                        normalize_trigger_emoji(str(e), custom=False)
                        for e in raw_emojis
                        if isinstance(e, str) and e.strip()
                    )
                )
                valid_emojis = tuple(e for e in emojis if e not in ("other", "custom"))
                if valid_emojis:
                    reactions.append(
                        ReactionTrigger(
                            agent_id=agent_id.strip(),
                            emojis=valid_emojis,
                            on_remove=on_remove,
                        )
                    )
                    continue
            logger.warning("Ignoring unknown or invalid reaction trigger: %r", entry)

    if not url_patterns and not reactions:
        return EMPTY_TRIGGERS
    return RoomTriggers(
        url_patterns=tuple(url_patterns),
        reactions=tuple(reactions),
    )


def matching_url_trigger_agents(triggers: RoomTriggers | None, body: str) -> set[str]:
    """Return agent IDs whose configured URL pattern matches `body`."""
    if triggers is None or not triggers.url_patterns or not body:
        return set()
    matched: set[str] = set()
    for rule in triggers.url_patterns:
        regex = NAMED_URL_PATTERNS.get(rule.pattern)
        if regex is not None and regex.search(body):
            matched.add(rule.agent_id)
    return matched


def matching_reaction_trigger_agents(
    triggers: RoomTriggers | None,
    *,
    raw_reaction: str,
    custom: bool,
    added: bool,
) -> tuple[str, list[str]]:
    """Return `(normalized_emoji, matched_agent_ids)` for an inbound reaction."""
    emoji = normalize_trigger_emoji(raw_reaction, custom=custom)
    if triggers is None or not triggers.reactions or emoji in ("other", "custom"):
        return emoji, []
    agents: list[str] = []
    for rule in triggers.reactions:
        if not added and not rule.on_remove:
            continue
        if emoji in rule.emojis and rule.agent_id not in agents:
            agents.append(rule.agent_id)
    return emoji, agents


class ReactionDeduper:
    """Bounded TTL cache preventing duplicate agent wakes when a platform
    re-delivers the same reaction event on reconnect."""

    def __init__(self, *, ttl_seconds: float = 60.0, max_entries: int = 2048) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._seen: OrderedDict[tuple[str, str, str, str, bool], float] = OrderedDict()

    def is_duplicate(
        self,
        *,
        room_id: str,
        message_ref: str,
        sender_id: str,
        emoji: str,
        added: bool,
        now: float | None = None,
    ) -> bool:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._ttl
        while self._seen:
            _, oldest = next(iter(self._seen.items()))
            if oldest < cutoff:
                self._seen.popitem(last=False)
            else:
                break
        key = (room_id, message_ref, sender_id, emoji, added)
        prev = self._seen.get(key)
        if prev is not None and prev >= cutoff:
            return True
        self._seen[key] = ts
        self._seen.move_to_end(key)
        while len(self._seen) > self._max:
            self._seen.popitem(last=False)
        return False


def format_reaction_trigger_message(
    *,
    agent_names: list[str],
    actor_label: str,
    emoji: str,
    added: bool,
    target_event_id: str,
) -> str:
    """Build a concise, unambiguous in-thread notification for triggered agents."""
    mentions = " ".join(f"@{name}" for name in agent_names)
    action = "reacted with" if added else "removed reaction"
    return (
        f"{mentions} [Reaction event] {actor_label} {action} :{emoji}: "
        f"on message {target_event_id}."
    )
