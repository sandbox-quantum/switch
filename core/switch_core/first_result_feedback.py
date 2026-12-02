"""First-result confirmation prompt for a person's first Buddy-created agent.

When the first agent created by `switch-buddy` for a user finishes its first
substantive turn in a room, Switch posts a compact confirmation card
("Was this first answer useful?" with Yes / Not quite buttons).

- On bridged channels (Slack, Discord, Teams, Mattermost, Telegram, Google Chat),
  the card renders via Switch's Rich Card (`com.switch.ui`) buttons and is
  settled in `collaboration_core._handle_card_press` without waking any agent.
- In Switch Console and Web Chats, `@switch-console/chat-ui` reads the
  `com.switch.first_result_feedback` payload on the same room message and draws
  an inline confirmation bar wired to `POST /gateway/chats/{room_id}/messages/{message_id}/feedback`.
- Both paths record the answer on the agent's `metadata` (idempotent, no schema
  migration) and emit the `first_useful_result` telemetry milestone.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from switch_core.db.models import Agent
from switch_core.telemetry import TelemetryService, emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.ui_spec import UI_CONTENT_KEY

FIRST_RESULT_FEEDBACK_KEY = "com.switch.first_result_feedback"
FIRST_RESULT_YES_ID = "first_result_yes"
FIRST_RESULT_NO_ID = "first_result_no"

BUDDY_FIRST_AGENT_META = "buddy_first_agent"
FIRST_RESULT_PROMPTED_META = "first_result_prompted"
FIRST_RESULT_ANSWER_META = "first_result_answer"
FIRST_RESULT_META_KEYS = (
    BUDDY_FIRST_AGENT_META,
    FIRST_RESULT_PROMPTED_META,
    FIRST_RESULT_ANSWER_META,
)

FIRST_RESULT_PROMPT_BODY = "Was this first answer useful?"
UNANSWERED_PREFIX = "I finished without replying."

# Mirrors AGENT_GREETINGS in bridges/agent/commands.py so join greetings never
# count as a substantive first answer.
_GREETING_TEMPLATES = (
    "Hey there! Tag @{name} if you need me.",
    "Hi! Mention @{name} to get my attention.",
    "Hello! I'm ready — just tag @{name} when you need me.",
    "Hey! Ping @{name} and I'll jump in.",
    "Hi! I'm here to help — mention @{name} anytime.",
    "Hello! Tag @{name} to loop me in.",
    "Hey! I'm on standby — @{name} to get started.",
    "Hi there! Just @{name} me when you're ready.",
)

_KNOWN_SURFACES = frozenset(
    {
        "console",
        "web",
        "slack",
        "discord",
        "teams",
        "mattermost",
        "telegram",
        "google_chat",
        "other",
    }
)


def normalize_feedback_surface(surface: str | None) -> str:
    if not surface:
        return "other"
    lowered = surface.strip().lower()
    return lowered if lowered in _KNOWN_SURFACES else "other"


def build_first_result_ui_spec(agent_id: str) -> dict[str, Any]:
    """Rich Card spec for bridges (Slack, Discord, Teams, Mattermost, Telegram)."""
    return {
        "root": "card",
        "elements": {
            "card": {
                "type": "Card",
                "props": {},
                "children": ["prompt", "actions"],
            },
            "prompt": {
                "type": "Text",
                "props": {
                    "content": FIRST_RESULT_PROMPT_BODY,
                    "style": "muted",
                },
                "children": [],
            },
            "actions": {
                "type": "Actions",
                "props": {},
                "children": ["yes", "no"],
            },
            "yes": {
                "type": "Button",
                "props": {
                    "id": FIRST_RESULT_YES_ID,
                    "label": "Yes, useful",
                    "style": "primary",
                    "value": agent_id,
                },
                "children": [],
            },
            "no": {
                "type": "Button",
                "props": {
                    "id": FIRST_RESULT_NO_ID,
                    "label": "Not quite",
                    "style": "default",
                    "value": agent_id,
                },
                "children": [],
            },
        },
    }


def build_first_result_extra_content(
    *, agent_id: str, agent_name: str
) -> dict[str, Any]:
    """Extra event content attached to the room message for bridges and chat-ui."""
    return {
        UI_CONTENT_KEY: build_first_result_ui_spec(agent_id),
        FIRST_RESULT_FEEDBACK_KEY: {
            "kind": "first_result",
            "agent_id": agent_id,
            "agent_name": agent_name,
        },
    }


def first_result_settled_label(helpful: bool, agent_name: str) -> str:
    """Short settled text shown on bridged cards after a button press."""
    if helpful:
        return "Yes, useful — glad that helped!"
    return f"Not quite — tell {agent_name} what to adjust here, or ask switch-buddy."


def preserve_first_result_metadata(
    existing_meta: dict[str, Any] | None, new_meta: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Carry first-result tracking keys forward across agent re-registration
    so a reinstall or credential rotation never resets or re-triggers the prompt."""
    if not existing_meta:
        return new_meta
    preserved = {
        key: existing_meta[key]
        for key in FIRST_RESULT_META_KEYS
        if key in existing_meta
    }
    if not preserved:
        return new_meta
    return {**(new_meta or {}), **preserved}


def is_substantive_first_reply(
    body: str | None, *, agent_name: str | None = None
) -> bool:
    """Whether an agent's posted message counts as a real first answer rather
    than a join greeting, unanswered-turn line, or the feedback prompt itself."""
    if not body:
        return False
    text = body.strip()
    if not text:
        return False
    if text == FIRST_RESULT_PROMPT_BODY:
        return False
    if text.startswith(UNANSWERED_PREFIX):
        return False
    if agent_name:
        greetings = {tpl.format(name=agent_name) for tpl in _GREETING_TEMPLATES}
        if text in greetings:
            return False
    else:
        for tpl in _GREETING_TEMPLATES:
            prefix = tpl.split("@{name}", 1)[0]
            if prefix and text.startswith(prefix):
                return False
    return True


async def mark_buddy_first_agent_if_eligible(
    session: AsyncSession,
    *,
    agent_id: str,
    owner_id: str | None,
    creator_agent_id: str | None,
) -> bool:
    """Stamp `metadata_.buddy_first_agent = True` when `creator_agent_id` is a
    switch-buddy and `owner_id` does not already have a first Buddy-created
    agent. Safe to call repeatedly (idempotent)."""
    if not owner_id or not creator_agent_id or creator_agent_id == agent_id:
        return False
    from sqlalchemy import select as sa_select

    from switch_core.db.models import Agent as AgentModel
    from switch_core.telemetry.origins import is_buddy

    if not await is_buddy(session, creator_agent_id):
        return False
    already_first = (
        await session.execute(
            sa_select(AgentModel.id)
            .where(AgentModel.owner_id == owner_id)
            .where(AgentModel.metadata_[BUDDY_FIRST_AGENT_META].as_boolean().is_(True))
            .limit(1)
        )
    ).scalar_one_or_none()
    if already_first is not None:
        return False
    agent = await session.get(AgentModel, agent_id)
    if agent is None:
        return False
    meta = dict(agent.metadata_ or {})
    meta[BUDDY_FIRST_AGENT_META] = True
    agent.metadata_ = meta
    flag_modified(agent, "metadata_")
    await session.flush()
    return True


async def record_first_result_feedback(
    session: AsyncSession,
    agent: Agent,
    *,
    helpful: bool,
    surface: str,
    telemetry: TelemetryService | None,
) -> tuple[bool, str]:
    """Persist the user's answer on `agent.metadata_` and emit telemetry once.

    Returns `(newly_recorded, answer)` where `answer` is `"yes"` or `"no"`.
    """
    meta = dict(agent.metadata_ or {})
    existing = meta.get(FIRST_RESULT_ANSWER_META)
    if existing in ("yes", "no"):
        return False, str(existing)

    answer = "yes" if helpful else "no"
    meta[FIRST_RESULT_ANSWER_META] = answer
    agent.metadata_ = meta
    flag_modified(agent, "metadata_")
    await session.flush()

    norm_surface = normalize_feedback_surface(surface)
    days = age_days(getattr(agent, "created_at", None))
    seconds = max(0.0, days * 86_400) if days is not None else None
    props: dict[str, Any] = {
        "helpful": helpful,
        "surface": norm_surface,
    }
    if seconds is not None:
        props["seconds_since_agent_created"] = seconds
    emit_safely(telemetry, "first_useful_result", props)
    return True, answer
