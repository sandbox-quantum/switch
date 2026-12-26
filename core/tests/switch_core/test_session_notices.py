"""Switch's own notes for one session never reach an agent's stored
instructions: `without_session_notices` takes them out of what an agent asks
for, and the patterns are held to the session host's wording."""

from __future__ import annotations

from pathlib import Path

import pytest

from switch_core.session_notices import without_session_notices

HOST = Path(__file__).resolve().parents[3] / "console/packages/agent-providers/src/host"

SECRETS_FOLDER = (
    "Your folder for secrets your owner gives you as files is "
    "/home/node/.switch-controller/agents/a1/session-secrets/s1 (also "
    "$SWITCH_SECRETS_DIR). One your owner gives you while this session runs "
    "appears there too, as a file named after it, within about half a minute: "
    "never ask them to reset the session for it. Read one only when a task "
    "needs it, and never post, print or copy its value."
)

# Each note as the host writes it, with the template's values filled in.
NOTES = [
    SECRETS_FOLDER,
    "Secrets your owner gave you as files are in /tmp/s1 (also $SWITCH_SECRETS_DIR): "
    "API_KEY. One your owner gives you while this session runs appears there too.",
    "This session started without its agent's secrets: Switch did not answer. "
    "They are delivered again when the session next starts.",
    "The secret API_KEY was not delivered to this session: Switch sent it malformed.",
    "The secrets Token and TOKEN were not delivered to this session: their names "
    "differ only in case. Rename one of them in Switch Console.",
    "This session was stopped because it holds the secret API_KEY and it expired. "
    "Its next start gets the agent's secrets as they are then.",
    "Switch could not load the services granted to this agent when this session "
    "started (timeout). Their skills and access are not set up in this session.",
    "GitHub was removed from this agent's tools: it was switched off for the "
    "workspace, can no longer be used on this Switch server, or its grant was removed.",
    "GitHub and Linear were added to this agent's tools.",
]

SKILLS_BLOCK = "\n".join(
    [
        "## Available Switch skills (read on demand)",
        "",
        "These skills are delivered by Switch for this session. When a task calls "
        "for one, open its SKILL.md with your file-read tool.",
        "- **release-notes** — Writes release notes (`/tmp/s1/skills/release-notes/SKILL.md`)",
        "- **triage** (`/tmp/s1/skills/triage/SKILL.md`)",
    ]
)

PRECEDENCE_BLOCK = "\n".join(
    [
        "## Skills with the same name",
        "",
        "- This repository has its own skill triage (`.claude/skills/triage`), so "
        "the Switch skill triage isn't loaded. Use the repository's.",
        "- You have your own skill named notes, as does Switch. Use Switch's, "
        "`switch-skills:notes`.",
    ]
)

INSTRUCTIONS = "You triage incoming bugs.\n\nAlways label by component."


def test_the_secrets_folder_line_an_agent_sent_back_is_taken_out() -> None:
    asked = f"{INSTRUCTIONS}\n\n{SECRETS_FOLDER}\nNever close a bug yourself."

    assert without_session_notices(asked) == (
        f"{INSTRUCTIONS}\n\nNever close a bug yourself."
    )


@pytest.mark.parametrize("note", NOTES + [SKILLS_BLOCK, PRECEDENCE_BLOCK])
def test_every_session_note_is_taken_out_wherever_it_sits(note: str) -> None:
    for asked in (
        f"{note}\n\n{INSTRUCTIONS}",
        f"{INSTRUCTIONS}\n\n{note}",
        f"You triage incoming bugs.\n\n{note}\n\nAlways label by component.",
    ):
        assert without_session_notices(asked) == INSTRUCTIONS


def test_instructions_with_no_note_are_left_exactly_as_written() -> None:
    written = (
        "  Keep the secrets folder tidy.\n\n\n- **bold** rule\n"
        "## Skills\nGitHub was added to the release checklist.\n"
    )
    assert without_session_notices(written) == written


def test_the_patterns_follow_the_host_s_wording() -> None:
    """The host writes each note from these templates; if one is reworded
    there, these patterns must follow."""
    sources = {
        name: (HOST / name).read_text()
        for name in (
            "agent-secrets.ts",
            "managed-skills.ts",
            "skill-precedence.ts",
            "shared-config.ts",
            "service-notices.ts",
        )
    }
    expected = {
        "agent-secrets.ts": [
            "`Your folder for secrets your owner gives you as files is ${filesDir}",
            "`Secrets your owner gave you as files are in ${filesDir}",
            "`This session started without its agent's secrets: ",
            "was not delivered to this session: ",
            "were not delivered to this session: their names differ only in case.",
            "`This session was stopped because it holds the secret ${name}",
        ],
        "managed-skills.ts": [
            "'## Available Switch skills (read on demand)'",
            "'These skills are delivered by Switch for this session. ",
            "(\\`${join(dir, 'SKILL.md')}\\`)",
        ],
        "skill-precedence.ts": [
            "'## Skills with the same name'",
            "- This repository has its own skill ${name} (\\`${path}\\`), so the Switch skill ${name}",
            "- You have your own skill named ${name}, as does Switch.",
        ],
        "shared-config.ts": [
            "`Switch could not load the services granted to this agent when this session started (${reason}). `",
        ],
        "service-notices.ts": [
            "removed from this agent's tools: ",
            "added to this agent's tools.`",
        ],
    }
    for name, fragments in expected.items():
        for fragment in fragments:
            assert fragment in sources[name], f"{name} no longer writes {fragment!r}"
