"""The notes an agent's session host adds to the agent's system context for
one session, kept out of the instructions the agent asks to be stored.

The host gives a session its Switch skill, its instructions and then notes
about that session alone (`console/packages/agent-providers/src/host`): where
its secrets are as files and which were not delivered (`agent-secrets.ts`),
the Switch skills it reads on demand (`managed-skills.ts`), skills sharing a
name (`skill-precedence.ts`), services it could not load or that changed
(`shared-config.ts`, `service-notices.ts`). A provider that takes all of it as
one text gives the agent no way to tell them apart, so an agent asked to add
a rule to its instructions can send its notes back with them: a device path
and a session folder stored as an instruction for every session after.

`without_session_notices` takes them out of what an agent asks for, before
the owner is shown the change. A test holds these patterns to the host's
wording.
"""

from __future__ import annotations

import re

# A note that is one line of its own.
_NOTICE_LINES = tuple(
    re.compile(pattern)
    for pattern in (
        r"^Your folder for secrets your owner gives you as files is \S",
        r"^Secrets your owner gave you as files are in \S",
        r"^This session started without its agent's secrets: ",
        r"^The secret .+ was not delivered to this session: ",
        r"^The secrets .+ were not delivered to this session: their names differ only in case\.",
        r"^This session was stopped because it holds the secret ",
        r"^Switch could not load the services granted to this agent when this session started \(",
        r" (?:was|were) removed from this agent's tools: .*(?:switched off for the workspace|grant)",
        r"^.+ (?:was|were) added to this agent's tools\.$",
    )
)

# A note that is a heading with the lines that belong to it.
_NOTICE_BLOCKS = {
    "## Available Switch skills (read on demand)": (
        re.compile(r"^These skills are delivered by Switch for this session\. "),
        re.compile(r"^- \*\*.+\*\*.*\(`.*SKILL\.md`\)$"),
    ),
    "## Skills with the same name": (
        re.compile(r"^- This repository has its own skill .+, so the Switch skill "),
        re.compile(r"^- You have your own skill named .+, as does Switch\. "),
    ),
}


def without_session_notices(text: str) -> str:
    """`text` without the notes a session host adds for one session; `text`
    as it is when it holds none."""
    lines = text.splitlines()
    kept: list[str] = []
    block: tuple[re.Pattern[str], ...] | None = None
    removed = False
    for line in lines:
        bare = line.strip()
        if block is not None:
            if not bare or any(part.search(bare) for part in block):
                continue
            block = None
        if bare in _NOTICE_BLOCKS:
            block = _NOTICE_BLOCKS[bare]
            removed = True
            continue
        if any(pattern.search(bare) for pattern in _NOTICE_LINES):
            removed = True
            continue
        kept.append(line)
    if not removed:
        return text
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")
