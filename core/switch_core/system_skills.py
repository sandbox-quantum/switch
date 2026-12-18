"""System skills shipped with Switch (e.g. switch-buddy's skills).

System skills are delivered alongside Switch and updated with the server. They
are never editable in the workspace Library and are omitted from the agent
page's Library skills list.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from switch_core.feature_flags import agent_secrets_enabled

# A block of a template skill about agent secrets, whole lines from the
# opening marker to the closing one, kept from the agent with the flag off.
_AGENT_SECRETS_BLOCK = re.compile(
    r"^<!-- if agent_secrets -->\n.*?^<!-- end agent_secrets -->\n?", re.M | re.S
)


def load_template_system_skills(folder: Path) -> list[dict[str, str]]:
    """Load system skills shipped under ``<folder>/skills/<name>/SKILL.md``
    (or legacy ``PLAYBOOK.md``)."""
    skills: list[dict[str, str]] = []
    skills_dir = folder / "skills"
    if skills_dir.is_dir():
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            skills.append(
                {
                    "name": skill_md.parent.name,
                    "content": skill_md.read_text(encoding="utf-8"),
                }
            )
    else:
        playbook = folder / "PLAYBOOK.md"
        if playbook.exists():
            skills.append(
                {
                    "name": f"{folder.name}-playbook",
                    "content": playbook.read_text(encoding="utf-8"),
                }
            )
    return skills


def served_template_skills(
    skills: list[dict[str, Any]], feature_flags: Mapping[str, bool]
) -> list[dict[str, Any]]:
    """A template's skills as an agent gets them: without their agent secrets
    blocks (``<!-- if agent_secrets -->`` … ``<!-- end agent_secrets -->``)
    when the ``agent_secrets`` flag is off."""
    if agent_secrets_enabled(feature_flags):
        return skills
    return [
        {**skill, "content": _AGENT_SECRETS_BLOCK.sub("", skill["content"])}
        if isinstance(skill.get("content"), str)
        else skill
        for skill in skills
    ]
