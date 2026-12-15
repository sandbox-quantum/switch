"""Deterministic room triggers: URL pattern matchers, canonical reactions,
schedule validation, deduplication, and echo suppression.

Triggers declared on a workflow room (stored in `room.metadata["workflow_triggers"]`
and `workflow_drafts.spec_json`) are evaluated without calling an LLM:

- `url_pattern`: matches canonical vendor resource URLs (`github_pr`,
  `linear_issue`, `pagerduty_incident`, `sentry_issue`, `datadog_monitor`).
- `reaction`: matches canonical emoji names (e.g. `rotating_light`, `eyes`,
  `rocket`, `check`) across Slack/Mattermost short names and Unicode emoji.
- `schedule`: validated cron + timezone specification delegating to
  `switch_core.room_schedules.next_cron_run`.

Echo suppression prevents agent replies, system/admin notices, workflow
kickoffs, and handoff posts from re-triggering rules in a loop, while still
allowing explicit user-initiated sandbox sample events to fire during testing.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    PLATFORM_MARKER,
)
from switch_core.room_schedules import ScheduleError, next_cron_run
from switch_core.telemetry.reactions import reaction_of

# Content metadata markers stamped on messages written by the workflow engine.
SANDBOX_SAMPLE_EVENT_KEY = "workflow_sandbox_event"
WORKFLOW_KICKOFF_KEY = "workflow_kickoff"
WORKFLOW_HANDOFF_KEY = "workflow_handoff"

TriggerKind = Literal["url_pattern", "reaction", "schedule"]

# Bounded TTL deduplication defaults so repeated URL pastes or reaction bursts
# in the same room do not fire duplicate trigger activations.
DEFAULT_DEDUPE_WINDOW_SECONDS = 300.0
DEFAULT_DEDUPE_MAX_ENTRIES = 4096


@dataclass(frozen=True)
class URLPatternSpec:
    """One registered deterministic URL matcher."""

    name: str
    label: str
    service: str
    pattern: re.Pattern[str]
    entity_key_fields: tuple[str, ...]


@dataclass(frozen=True)
class URLMatch:
    """A single matched resource URL extracted from a message body."""

    pattern: str
    service: str
    url: str
    dedupe_key: str
    groups: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RoomTriggerConfig:
    """Normalized trigger rule attached to a room."""

    kind: TriggerKind
    pattern: str | None = None
    emojis: tuple[str, ...] = ()
    cron: str | None = None
    timezone: str = "UTC"
    label: str | None = None


@dataclass(frozen=True)
class HandoffTriggerConfig:
    """Deterministic reaction fast-path attached to a declared room handoff."""

    from_room: str
    to_room: str
    label: str
    deterministic_reactions: tuple[str, ...]


@dataclass(frozen=True)
class TriggerMatch:
    """A deterministic trigger activation produced from a message or reaction."""

    kind: Literal["url_pattern", "reaction"]
    trigger: RoomTriggerConfig
    dedupe_key: str
    pattern: str | None = None
    url: str | None = None
    groups: dict[str, str] = field(default_factory=dict)
    reaction: str | None = None


@dataclass(frozen=True)
class HandoffTriggerMatch:
    """A deterministic reaction handoff activation between two linked rooms."""

    from_room: str
    to_room: str
    label: str
    reaction: str
    dedupe_key: str


# Trailing punctuation that commonly follows a pasted URL in chat prose.
_URL_TRAIL = r"(?=$|[\s\)\]\}>,;\"'\.!?:])"

_URL_PATTERNS: tuple[URLPatternSpec, ...] = (
    URLPatternSpec(
        name="github_pr",
        label="GitHub Pull Request URL",
        service="github",
        pattern=re.compile(
            r"https://github\.com/"
            r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/"
            r"(?P<repo>[A-Za-z0-9._-]{1,100})/"
            r"pull/(?P<number>[1-9][0-9]*)"
            r"(?:/(?:files|commits|checks))?/?(?:\?[^\s\)\]\}>\"'\.!?:]*)?(?:#[^\s\)\]\}>\"'\.!?:]*)?"
            + _URL_TRAIL,
            re.IGNORECASE,
        ),
        entity_key_fields=("owner", "repo", "number"),
    ),
    URLPatternSpec(
        name="linear_issue",
        label="Linear Issue URL",
        service="linear",
        pattern=re.compile(
            r"https://linear\.app/"
            r"(?P<workspace>[A-Za-z0-9_-]{1,64})/"
            r"issue/(?P<issue_key>[A-Za-z][A-Za-z0-9]{0,9}-[1-9][0-9]*)"
            r"(?:/[A-Za-z0-9._-]+)?/?(?:\?[^\s\)\]\}>\"'\.!?:]*)?(?:#[^\s\)\]\}>\"'\.!?:]*)?"
            + _URL_TRAIL,
            re.IGNORECASE,
        ),
        entity_key_fields=("workspace", "issue_key"),
    ),
    URLPatternSpec(
        name="pagerduty_incident",
        label="PagerDuty Incident URL",
        service="pagerduty",
        pattern=re.compile(
            r"https://(?P<subdomain>[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
            r"\.pagerduty\.com/incidents/(?P<incident_id>[A-Za-z0-9]{4,32})"
            r"(?:/[A-Za-z0-9._/-]*)?(?:\?[^\s\)\]\}>\"']*)?(?:#[^\s\)\]\}>\"']*)?"
            + _URL_TRAIL,
            re.IGNORECASE,
        ),
        entity_key_fields=("subdomain", "incident_id"),
    ),
    URLPatternSpec(
        name="sentry_issue",
        label="Sentry Issue URL",
        service="sentry",
        pattern=re.compile(
            r"https://(?:"
            r"(?P<org>[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)\.sentry\.io/issues/"
            r"|sentry\.io/organizations/(?P<org_alt>[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)/issues/"
            r")(?P<issue_id>[0-9]{1,20})"
            r"(?:/[A-Za-z0-9._/-]*)?(?:\?[^\s\)\]\}>\"']*)?(?:#[^\s\)\]\}>\"']*)?"
            + _URL_TRAIL,
            re.IGNORECASE,
        ),
        entity_key_fields=("org", "issue_id"),
    ),
    URLPatternSpec(
        name="datadog_monitor",
        label="Datadog Monitor URL",
        service="datadog",
        pattern=re.compile(
            r"https://app\.(?P<site>(?:(?:us3|us5|ap1)\.)?datadoghq\.com|datadoghq\.eu|ddog-gov\.com)"
            r"/monitors/(?P<monitor_id>[0-9]{1,20})"
            r"(?:/[A-Za-z0-9._/-]*)?(?:\?[^\s\)\]\}>\"']*)?(?:#[^\s\)\]\}>\"']*)?"
            + _URL_TRAIL,
            re.IGNORECASE,
        ),
        entity_key_fields=("site", "monitor_id"),
    ),
)

URL_PATTERN_REGISTRY: dict[str, URLPatternSpec] = {
    spec.name: spec for spec in _URL_PATTERNS
}
KNOWN_URL_PATTERNS: frozenset[str] = frozenset(URL_PATTERN_REGISTRY)


# Additional workflow-oriented reactions beyond telemetry's common table.
_EXTRA_REACTION_SHORTS: dict[str, str] = {
    "rotating_light": "rotating_light",
    "siren": "rotating_light",
    "alarm": "rotating_light",
    "police_car_light": "rotating_light",
    "mag": "mag",
    "mag_right": "mag",
    "magnifying_glass": "mag",
    "wrench": "wrench",
    "shield": "shield",
    "pushpin": "pushpin",
    "pin": "pushpin",
    "lock": "lock",
    "bell": "bell",
    "memo": "memo",
    "bug": "bug",
    "bookmark": "bookmark",
    "zap": "zap",
    "sos": "sos",
}

_EXTRA_REACTION_CHARS: dict[str, str] = {
    "🚨": "rotating_light",
    "🔍": "mag",
    "🔎": "mag",
    "🔧": "wrench",
    "🛡": "shield",
    "🛡️": "shield",
    "📌": "pushpin",
    "🔒": "lock",
    "🔔": "bell",
    "📝": "memo",
    "🐛": "bug",
    "🔖": "bookmark",
    "⚡": "zap",
    "🆘": "sos",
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

_SHORT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_+-]{0,63}$")


def canonicalize_reaction(raw: str, *, custom: bool = False) -> str:
    """Normalize a reaction emoji or short name to a canonical token.

    Accepts Unicode characters (`🚨`, `👀`, `🔄`, `🔵`), Slack/Mattermost short names
    (`rotating_light`, `:arrows_counterclockwise:`, `+1::skin-tone-2`), and custom
    workspace emoji names. Raises `ValueError` for empty input.
    """
    from switch_core.bridges.collaboration.reactions import canonical_shortcode

    text = raw.strip()
    if not text:
        raise ValueError("Reaction emoji must not be empty.")
    short = text.strip(":").split("::", 1)[0].strip().lower()
    if custom:
        if not short:
            raise ValueError("Custom reaction name must not be empty.")
        return short

    # Consult telemetry first for its established group names (e.g. `thumbsup`,
    # `check`, `eyes`) so existing workflow specs keep stable tokens, then the
    # unified cross-platform reactions table (covering `arrows_counterclockwise`,
    # status circles `🔵`/`🟡`/`🔴`/`🟢`, `camera_with_flash`, etc.).
    if short in _EXTRA_REACTION_SHORTS:
        return _EXTRA_REACTION_SHORTS[short]

    stripped = text
    for mod in _EMOJI_MODIFIERS:
        stripped = stripped.replace(mod, "")
    for candidate in (text, stripped):
        if candidate in _EXTRA_REACTION_CHARS:
            return _EXTRA_REACTION_CHARS[candidate]

    telemetry = reaction_of(text, custom=False)
    if telemetry.name not in ("other", "custom"):
        return telemetry.name

    unified = canonical_shortcode(text)
    if unified is not None:
        return unified

    if _SHORT_NAME_RE.fullmatch(short):
        return short
    return stripped or text


def validate_url_pattern(name: str) -> URLPatternSpec:
    """Look up a registered URL pattern matcher or raise `ValueError`."""
    spec = URL_PATTERN_REGISTRY.get(name)
    if spec is None:
        known = ", ".join(sorted(KNOWN_URL_PATTERNS))
        raise ValueError(
            f"Unknown url_pattern trigger {name!r}. Supported patterns: {known}."
        )
    return spec


def validate_schedule_trigger(
    cron: str, timezone: str = "UTC", *, now: datetime | None = None
) -> datetime:
    """Validate a workflow schedule trigger and return its next UTC fire time."""
    reference = now if now is not None else datetime.now(UTC)
    try:
        return next_cron_run(cron, timezone, reference)
    except ScheduleError as exc:
        raise ValueError(str(exc)) from exc


def match_url_pattern(pattern_name: str, text: str) -> list[URLMatch]:
    """Extract all unique entity matches for `pattern_name` in `text`."""
    spec = validate_url_pattern(pattern_name)
    if not text:
        return []

    matches: list[URLMatch] = []
    seen_keys: set[str] = set()
    for match in spec.pattern.finditer(text):
        raw_groups = match.groupdict()
        groups: dict[str, str] = {}
        for key, value in raw_groups.items():
            if value is None:
                continue
            if key == "org_alt":
                groups.setdefault("org", value)
            else:
                groups[key] = value
        entity_parts = [
            groups.get(field, "").lower() for field in spec.entity_key_fields
        ]
        dedupe_key = f"{spec.name}:" + "/".join(entity_parts)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        matches.append(
            URLMatch(
                pattern=spec.name,
                service=spec.service,
                url=match.group(0),
                dedupe_key=dedupe_key,
                groups=groups,
            )
        )
    return matches


def is_echo_suppressed(
    *,
    sender_kind: str,
    content: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a message must not activate room triggers.

    Agent replies, admin/platform system notices, auto-replies, workflow
    kickoffs, and workflow handoffs are suppressed so triggers cannot loop.
    User-initiated sandbox sample events explicitly opt in to trigger matching.
    """
    payload = content or {}
    if payload.get(SANDBOX_SAMPLE_EVENT_KEY) is True:
        return False
    if sender_kind in ("agent", "system", "bot"):
        return True
    if payload.get(ADMIN_MARKER) or payload.get(PLATFORM_MARKER):
        return True
    if payload.get(AUTO_REPLY_FLAG):
        return True
    if payload.get(WORKFLOW_KICKOFF_KEY) or payload.get(WORKFLOW_HANDOFF_KEY):
        return True
    return False


class TriggerDeduplicator:
    """Bounded in-memory TTL deduplicator for deterministic trigger activations."""

    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_DEDUPE_WINDOW_SECONDS,
        max_entries: int = DEFAULT_DEDUPE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive.")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive.")
        self._window = window_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._seen: OrderedDict[tuple[str, str, str], float] = OrderedDict()

    def is_duplicate(self, room_id: str, trigger_kind: str, dedupe_key: str) -> bool:
        """Return True if this activation is already inside the TTL window (read-only)."""
        now = self._clock()
        self._prune_expired(now)
        key = (room_id, trigger_kind, dedupe_key)
        expires_at = self._seen.get(key)
        return expires_at is not None and expires_at > now

    def claim(self, room_id: str, trigger_kind: str, dedupe_key: str) -> bool:
        """Return True and record the activation if not seen within the TTL window."""
        now = self._clock()
        self._prune_expired(now)
        key = (room_id, trigger_kind, dedupe_key)
        expires_at = self._seen.get(key)
        if expires_at is not None and expires_at > now:
            return False
        self._seen[key] = now + self._window
        self._seen.move_to_end(key)
        while len(self._seen) > self._max_entries:
            self._seen.popitem(last=False)
        return True

    def _prune_expired(self, now: float) -> None:
        while self._seen:
            oldest_key, expires_at = next(iter(self._seen.items()))
            if expires_at > now:
                break
            self._seen.pop(oldest_key, None)


def evaluate_message_triggers(
    *,
    room_id: str,
    body: str,
    triggers: Sequence[RoomTriggerConfig],
    sender_kind: str = "human",
    content: Mapping[str, Any] | None = None,
    deduplicator: TriggerDeduplicator | None = None,
    commit: bool = True,
) -> list[TriggerMatch]:
    """Evaluate all `url_pattern` triggers on a room message.

    Applies echo suppression first, extracts every matching canonical URL, and
    deduplicates both within the message and (when `deduplicator` is provided)
    across recent activations in `room_id`. Pass ``commit=False`` to check the
    deduplicator without mutating it (so callers can call ``deduplicator.claim``
    after a database transaction commits).
    """
    if is_echo_suppressed(sender_kind=sender_kind, content=content):
        return []
    if not body or not triggers:
        return []

    activations: list[TriggerMatch] = []
    seen_in_message: set[str] = set()
    for trigger in triggers:
        if trigger.kind != "url_pattern" or not trigger.pattern:
            continue
        for url_match in match_url_pattern(trigger.pattern, body):
            if url_match.dedupe_key in seen_in_message:
                continue
            if deduplicator is not None:
                if commit:
                    if not deduplicator.claim(
                        room_id, "url_pattern", url_match.dedupe_key
                    ):
                        continue
                elif deduplicator.is_duplicate(
                    room_id, "url_pattern", url_match.dedupe_key
                ):
                    continue
            seen_in_message.add(url_match.dedupe_key)
            activations.append(
                TriggerMatch(
                    kind="url_pattern",
                    trigger=trigger,
                    dedupe_key=url_match.dedupe_key,
                    pattern=url_match.pattern,
                    url=url_match.url,
                    groups=dict(url_match.groups),
                )
            )
    return activations


def evaluate_reaction_triggers(
    *,
    room_id: str,
    message_ref: str,
    raw_reaction: str,
    added: bool,
    triggers: Sequence[RoomTriggerConfig],
    handoffs: Sequence[HandoffTriggerConfig] = (),
    sender_kind: str = "human",
    custom: bool = False,
    deduplicator: TriggerDeduplicator | None = None,
) -> tuple[list[TriggerMatch], list[HandoffTriggerMatch]]:
    """Evaluate reaction triggers and deterministic reaction handoffs.

    Only reaction additions (`added=True`) from non-echo senders fire.
    """
    if not added or sender_kind in ("agent", "system", "bot"):
        return [], []
    if not raw_reaction.strip():
        return [], []

    canonical = canonicalize_reaction(raw_reaction, custom=custom)
    trigger_matches: list[TriggerMatch] = []
    handoff_matches: list[HandoffTriggerMatch] = []

    for trigger in triggers:
        if trigger.kind != "reaction" or not trigger.emojis:
            continue
        configured = {canonicalize_reaction(e) for e in trigger.emojis}
        if canonical not in configured:
            continue
        dedupe_key = f"reaction:{message_ref}:{canonical}"
        if deduplicator is not None and not deduplicator.claim(
            room_id, "reaction", dedupe_key
        ):
            continue
        trigger_matches.append(
            TriggerMatch(
                kind="reaction",
                trigger=trigger,
                dedupe_key=dedupe_key,
                reaction=canonical,
            )
        )

    for handoff in handoffs:
        if not handoff.deterministic_reactions:
            continue
        configured = {canonicalize_reaction(e) for e in handoff.deterministic_reactions}
        if canonical not in configured:
            continue
        dedupe_key = (
            f"handoff:{handoff.from_room}->{handoff.to_room}:{message_ref}:{canonical}"
        )
        if deduplicator is not None and not deduplicator.claim(
            room_id, "handoff_reaction", dedupe_key
        ):
            continue
        handoff_matches.append(
            HandoffTriggerMatch(
                from_room=handoff.from_room,
                to_room=handoff.to_room,
                label=handoff.label,
                reaction=canonical,
                dedupe_key=dedupe_key,
            )
        )

    return trigger_matches, handoff_matches
