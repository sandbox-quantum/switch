"""System skills shipped with Switch (e.g. switch-buddy's skills).

System skills are delivered alongside Switch and updated with the server. They
are never editable in the workspace Library and are omitted from the agent
page's Library skills list.
"""

from __future__ import annotations

from pathlib import Path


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
