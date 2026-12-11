"""Templates that come with Switch: served on every workspace from the
package, the managed document where a template has two, never changed."""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

import yaml

from switch_core.agent_icon import BUDDY_ICON_URL, BUDDY_ICON_VERSION, platform_icon_url
from switch_core.agent_templates import repo_note
from switch_core.management.schemas import MAX_INSTRUCTIONS_BYTES
from switch_core.official_templates import (
    _SHIPPED,
    OfficialTemplate,
    current_revision,
    official_template,
    official_templates,
    released_agent_fingerprints,
    revisions,
)
from switch_core.providers.registry import provider_ids
from switch_core.template_installs import fingerprints, render_agents
from switch_core.template_lint import lint_template

_REPO = Path(__file__).resolve().parents[3]
_PACKAGED = _REPO / "core" / "switch_core" / "official_templates"


_BUDDY_DIR = _PACKAGED / "switch-buddy"
_BUDDY_SKILLS_DIR = _BUDDY_DIR / "skills"


def _buddy_skill_files() -> list[Path]:
    return sorted(_BUDDY_SKILLS_DIR.glob("*/SKILL.md"))


def _buddy_skills_text() -> str:
    return "\n\n".join(p.read_text(encoding="utf-8") for p in _buddy_skill_files())


def _agent_templates() -> list[OfficialTemplate]:
    """The official agent templates, without the room templates (see
    test_official_room_templates)."""
    return [t for t in official_templates() if t.kind == "agent"]


def test_switch_buddy_reads_the_published_docs_not_a_clone():
    """switch-buddy fetches the published docs rather than cloning the
    repository: a new user's machine may have no git, and the first reply
    must not wait on a clone."""
    instructions = _buddy_and_playbook_words()
    assert "https://docs.switchagents.ai/llms.txt" in instructions
    assert "https://docs.switchagents.ai/llms-full.txt" in instructions
    assert "git clone" not in instructions
    template = yaml.safe_load(
        (_PACKAGED / "switch-buddy" / "template.yaml").read_text(encoding="utf-8")
    )
    assert "repo" not in template["resources"]["buddy"]


def test_the_instructions_are_written_in_and_the_documents_are_clean():
    for template in _agent_templates():
        data = yaml.safe_load(template.content)
        agent = (
            next(iter(data["resources"].values()))
            if "resources" in data
            else data["agent"]
        )
        assert len(agent["instructions"]) > 1000
        result = lint_template(template.content)
        assert result.errors == [] and result.warnings == [], template.id


def test_every_official_template_s_instructions_fit_the_server_limit():
    """The server refuses longer agent instructions, so an AGENT.md past it
    is a template nobody can create."""
    for template in _agent_templates():
        data = yaml.safe_load(template.content)
        agents = (
            [r for r in data["resources"].values() if r["type"] == "agent"]
            if "resources" in data
            else [data["agent"]]
        )
        for agent in agents:
            # A template with a repo appends its note to the instructions.
            note = repo_note(agent["repo"]) if agent.get("repo") else ""
            size = len((agent["instructions"] + note).encode())
            assert size <= MAX_INSTRUCTIONS_BYTES, (template.id, size)


def test_switch_buddy_is_the_one_official_agent_template():
    assert [t.id for t in _agent_templates()] == ["official:switch-buddy"]
    buddy = official_template("official:switch-buddy")
    assert buddy is not None
    agent = yaml.safe_load(buddy.content)["resources"]["buddy"]
    assert agent["can_manage_agents"] is True
    assert agent["addressing"] == "owner-agents"


def test_switch_buddy_tells_a_person_not_to_run_it():
    """Switch Console makes each person's buddy itself, so a client greys Run
    on it."""
    buddy = official_template("official:switch-buddy")
    assert buddy is not None
    assert buddy.run_blocked_reason == (
        "Switch Console sets up your switch-buddy for you."
    )


def test_switch_buddy_puts_itself_in_the_rooms_it_creates():
    """create_room does not add its caller, and an agent can only change a
    room it is in, so buddy is told to list itself and why."""
    instructions = _buddy_and_playbook_words()
    assert "put your own name in `agent_names`" in instructions
    assert "`create_room` does not add you" in instructions
    assert "you can only change a room you are in" in instructions


def test_switch_buddy_describes_the_default_addressing():
    instructions = _buddy_and_playbook_words()
    assert "A new agent answers its owner and the owner's own agents" in instructions
    assert "A new agent answers only its owner" not in instructions


def _buddy_words() -> str:
    return " ".join((_BUDDY_DIR / "AGENT.md").read_text().split())


def _buddy_and_playbook_words() -> str:
    return " ".join([_buddy_words(), " ".join(_buddy_skills_text().split())])


def _playbook_table(heading: str) -> dict[str, list[str]]:
    """A skill table's rows, by their first cell, as the comma-separated
    names in the second."""
    section = _buddy_skills_text().split(f"## {heading}", 1)[1].split("\n## ", 1)[0]
    rows = [
        [cell.strip() for cell in row.split("|")[1:3]]
        for row in section.splitlines()
        if row.startswith("| ") and "---" not in row and "Their answer" not in row
    ]
    return {
        answer: [name.strip() for name in names.split(",")] for answer, names in rows
    }


def test_switch_buddy_asks_the_work_question_openly_with_skip():
    instructions = _buddy_and_playbook_words()
    assert (
        '"Let\'s create a useful agent for you! What do you mostly work on?"'
        in instructions
    )
    assert "Not a question form. Any answer is enough, a job title included" in (
        instructions
    )
    assert "don't ask what is repetitive or eats their day" in instructions
    assert "Propose one agent for their role, straight away." in instructions
    assert "not an agent for one task" in instructions
    assert "the work question is a form" not in instructions
    assert "Do not repeat it as text." in instructions
    assert 'ask the work question and run "Their first agent"' in instructions


def test_switch_buddy_offers_skip_on_every_onboarding_step():
    instructions = _buddy_and_playbook_words()
    assert 'Every onboarding step has "Skip for now".' in instructions
    assert '"No problem, you can come back to this any time."' in instructions
    assert "Skip for now: the skip line, then stop suggesting" in instructions
    assert "Open questions (their job" not in instructions
    assert '"Which tools should your agent work with? Pick all that apply"' in (
        instructions
    )
    assert "multi-select question with up to three connectors" in instructions
    assert "ends with **Something else** and **Skip for now**" in instructions


def test_switch_buddy_suggests_only_connectors_switch_has():
    rows = _playbook_table("Onboarding connectors")
    catalog = {
        yaml.safe_load(path.read_text())["name"]
        for path in (_PACKAGED.parent / "connections" / "catalog").glob("*/*.yaml")
    }
    names = {name for names in rows.values() for name in names}
    assert set(rows) == {
        "Engineering",
        "Product",
        "Design",
        "Sales",
        "Marketing",
        "Other, or skipped",
    }
    assert names <= catalog, names - catalog


def test_switch_buddy_suggests_only_room_templates_switch_ships():
    rows = _playbook_table("Room templates by work")
    catalogue = yaml.safe_load((_PACKAGED / "rooms" / "catalogue.yaml").read_text())
    ids = {template for templates in rows.values() for template in templates}
    assert len(rows) == 6 and all(len(templates) <= 3 for templates in rows.values())
    assert {f"official:{slug}" for slug in catalogue} >= ids, ids


def test_switch_buddy_offers_templates_for_a_new_room_and_confirms_first():
    instructions = _buddy_and_playbook_words()
    assert (
        "Unless this chat already says what they work on, ask the work question first."
        in instructions
    )
    assert 'One form, "Start from a template?"' in instructions
    assert 'plus "Start from scratch". None listed: leave the form out.' in instructions
    assert (
        "then confirm in one proposal (the room's name, the agents it adds, where it lives)"
        in instructions
    )
    assert "`run_template` after a yes." in instructions


def test_switch_buddy_knows_both_home_chips_and_template_rooms_are_private():
    instructions = _buddy_and_playbook_words()
    assert (
        '"Create a new room" and "Create a room for my team" send just that'
        in instructions
    )
    assert (
        "from an official room template whose room came back private" in instructions
        or "or ran an official room template whose room came back private"
        in instructions
    )


def test_switch_buddy_never_loops_on_a_refused_room():
    """A run refused for lack of "can manage agents" falls back to building the
    room; one refused over their linked account offers linking or public, and
    is never retried into the same refusal."""
    instructions = _buddy_and_playbook_words()
    assert "A refusal: say why, once, in plain words." in instructions
    # Every linked-account refusal from a private channel ends with these words.
    assert (
        'One ending "or choose a public channel" is about their linked account'
        in instructions
    )
    # run_template takes no channel_type: public is a room from scratch, never the template.
    assert (
        "or a public room from scratch (`create_room` with `channel_type` "
        '"channel_public"). A template can\'t be made public: never offer that. '
        "Never retry into the same refusal." in instructions
    )
    assert (
        "Any other refusal of a template (you can't manage agents, say): go on as for "
        '"Start from scratch".'
    ) in instructions


def test_an_unknown_official_id_is_none():
    assert official_template("official:nope") is None


def test_a_release_records_a_revision_for_each_template_that_changed(
    tmp_path, monkeypatch
):
    """At release time, `record-all` adds a revision for each template whose
    files changed since its last one, after the ones already there, and
    leaves the others alone."""
    for shipped in _SHIPPED:
        shutil.copytree(_PACKAGED / shipped.slug, tmp_path / shipped.slug)
    monkeypatch.setattr(revisions, "_HERE", tmp_path)
    revisions.record_all()
    before = {s.slug: revisions.recorded(s.slug) for s in _SHIPPED}
    assert not any(revisions.stale(s.slug) for s in _SHIPPED)

    with (tmp_path / "switch-buddy" / "AGENT.md").open("a") as agent_md:
        agent_md.write("\nOne more thing.\n")

    assert revisions.stale("switch-buddy")
    assert revisions.record_all() == {"switch-buddy": len(before["switch-buddy"]) + 1}
    after = revisions.recorded("switch-buddy")
    assert after[:-1] == before["switch-buddy"]
    assert after[-1]["agents"] != before["switch-buddy"][-1]["agents"]
    assert revisions.record_all() == {}


def test_a_template_is_served_at_its_last_revision():
    buddy = official_template("official:switch-buddy")
    assert buddy is not None
    assert buddy.version == revisions.recorded("switch-buddy")[-1]["revision"]
    assert buddy.version == current_revision("switch-buddy")


def test_what_a_revision_sets_on_its_agents_does_not_depend_on_who_runs_it():
    """Old agents are matched against the fingerprints of every revision,
    rendered with sample inputs; a person's own inputs must give the same."""
    for shipped in _SHIPPED:
        document = official_template(f"official:{shipped.slug}")
        assert document is not None
        sample = revisions.entry_for(_PACKAGED / shipped.slug)["agents"]
        inputs = {
            name: value
            for name, value in {"agent_name": "switch-buddy-zoe"}.items()
            if name in (yaml.safe_load(document.content).get("params") or {})
        }
        mine = render_agents(
            document.content,
            inputs,
            {
                "$creator": "zoe",
                "$creator_email": "zoe@example.com",
                "$date": "2026-10-26",
                "$timestamp": "1793000000",
            },
        )
        assert {k: fingerprints(v) for k, v in mine.items()} == sample, shipped.slug


def test_released_fingerprints_list_every_revision_newest_first():
    released = released_agent_fingerprints("switch-buddy")
    assert [revision for revision, _ in released] == list(
        range(current_revision("switch-buddy"), 0, -1)
    )
    assert all("buddy" in agents for _, agents in released)


def test_switch_buddy_offers_every_provider_switch_runs():
    """The template's provider param lists the providers to try in order; a
    provider added to Switch and not to it is one buddy is never created
    with outside Switch Console, which always names one."""
    template = yaml.safe_load(
        (_PACKAGED / "switch-buddy" / "template.yaml").read_text(encoding="utf-8")
    )
    assert sorted(template["params"]["provider"]["default"]) == sorted(provider_ids())


def test_switch_buddy_declares_the_inputs_switch_console_fills():
    """Switch Console fills these when it creates a buddy (create-buddy.ts),
    and the server refuses an input a template does not declare: dropping or
    renaming one stops every Console that sends it from creating a buddy."""
    template = yaml.safe_load(
        (_PACKAGED / "switch-buddy" / "template.yaml").read_text(encoding="utf-8")
    )
    assert {"agent_name", "provider", "machine"} <= set(template["params"])


def test_switch_buddy_s_icon_is_in_the_repository_where_its_link_points():
    """Every buddy any release ever created carries this link, and the chat
    apps load the picture from it: the file it names on the main branch must
    stay where it is, or every buddy's face breaks for every release at once."""
    template = yaml.safe_load(
        (_PACKAGED / "switch-buddy" / "template.yaml").read_text(encoding="utf-8")
    )
    prefix = "https://raw.githubusercontent.com/sandbox-quantum/switch/main/"
    icon_url = template["resources"]["buddy"]["icon_url"]
    assert icon_url.startswith(prefix), icon_url
    path = _REPO / icon_url.removeprefix(prefix)
    assert path.is_file(), (
        f"{path.relative_to(_REPO)} is gone, and every switch-buddy's icon links "
        "to it there. Put it back: older releases go on creating buddies with this link."
    )


# The picture every switch-buddy shows, by its SHA-256. Changing it changes
# every buddy's face in every chat app at once, for every release: update this
# only when the picture is meant to change, in the same pull request.
_SWITCH_BUDDY_ICON_SHA256 = (
    "7c12a94a9d71d93c8331120ef1d54f572e424e557033e2077df82e95a493df86"
)

# Where the picture is: the one the chat apps load from the main branch, and
# the copies the dashboard and Console show without loading it from there.
_SWITCH_BUDDY_ICON_COPIES = (
    "assets/switch-buddy.png",
    "gateway/public/switch-buddy.png",
    "console/apps/switch-console-desktop/src/assets/images/switch-buddy/avatar.png",
)


def test_switch_buddy_s_icon_is_the_picture_it_is_meant_to_be():
    """The file the template links to is loaded straight from the main branch,
    so anything that lands there over it becomes every buddy's face, with
    nothing else to catch it. Each copy is checked against the one picture,
    so the dashboard and Console cannot drift from the chat apps either."""
    for copy in _SWITCH_BUDDY_ICON_COPIES:
        digest = hashlib.sha256((_REPO / copy).read_bytes()).hexdigest()
        assert digest == _SWITCH_BUDDY_ICON_SHA256, (
            f"{copy} is not switch-buddy's picture. If the picture is meant to change, "
            "change every copy and _SWITCH_BUDDY_ICON_SHA256 together; if not, put it back."
        )


def test_chat_apps_are_handed_switch_buddy_s_picture_under_its_current_version():
    """Chat apps cache an icon by its URL, so one that loaded an earlier
    picture would go on showing it: the address they are handed carries the
    picture's own digest, and changes whenever the picture does."""
    template = yaml.safe_load((_BUDDY_DIR / "template.yaml").read_text())
    assert template["resources"]["buddy"]["icon_url"] == BUDDY_ICON_URL
    assert _SWITCH_BUDDY_ICON_SHA256.startswith(BUDDY_ICON_VERSION), (
        "BUDDY_ICON_VERSION must be the start of the picture's SHA-256: update it with "
        "_SWITCH_BUDDY_ICON_SHA256, or chat apps keep showing the picture they cached."
    )
    assert (
        platform_icon_url(BUDDY_ICON_URL) == f"{BUDDY_ICON_URL}?v={BUDDY_ICON_VERSION}"
    )
    other = "https://example.com/avatar.png"
    assert platform_icon_url(other) == other


def test_switch_buddy_makes_every_private_room_private_in_switch():
    """create_room defaults read and write visibility to public whatever the
    channel type, so a private onboarding room must name both as private or
    workspace nonmembers can find it and change its instructions."""
    text = (_BUDDY_DIR / "AGENT.md").read_text()
    items = re.split(r"\n\s*(?:- |\d+\. )", text)
    items += _buddy_skills_text().split("\n## ")
    private_rooms = [i for i in items if "channel_private" in i or "include_owner" in i]
    assert len(private_rooms) >= 3
    for item in private_rooms:
        item = " ".join(item.split())
        assert '`read_visibility` and `write_visibility` "private"' in item, item


def test_switch_buddy_has_itself_invited_to_a_chat_the_person_makes():
    """A chat the person makes holds only the agents they invite, and buddy
    must be in it to hand off there."""
    text = _buddy_and_playbook_words()
    assert "`/invite_agent @<your-name>`" in text
    assert "`!invite-agent @<your-name>`" in text


def test_switch_buddy_tells_telegram_users_to_reply_to_the_bot():
    """Telegram privacy mode means the bot sees only commands and replies to
    its messages, so buddy must tell people to reply when mentioning agents."""
    text = _buddy_and_playbook_words()
    assert (
        "reply to the bot's message" in text
        or "reply to the Switch bot's message" in text
    )


def test_switch_buddy_offers_google_chat_only_where_the_server_has_it():
    """Google Chat is behind a server feature flag, so buddy names it only
    when its context lists it, and its always-on text does not name it."""
    assert "Google Chat" not in _buddy_words()
    section = _google_chat_section()
    assert "Only some servers have it." in section
    assert "only when `get_my_context` lists it" in section
    assert "`messaging_apps.connected`" in section
    assert "`how_to_add`" in section


def test_switch_buddy_promises_no_hand_off_on_google_chat():
    """Switch cannot open a direct chat on Google Chat, and makes a space only
    with a person's sign-in most connections lack, so the person comes to
    buddy: a direct chat with the Switch app, or a space they add it to."""
    section = _google_chat_section()
    assert "never promise a private channel, a hand-off or a first message" in section
    assert "A direct chat with the Switch app" in section
    assert "Add apps" in section
    assert "`!invite-agent @<your-name>`" in section
    assert "mention the Switch app and the agent's name together" in section
    # The direct chat with the app is a room here, unlike elsewhere.
    assert "Google Chat is the exception" in " ".join(_buddy_skills_text().split())
    # No docs page of its own yet: nothing to fetch or guess.
    assert "docs.switchagents.ai" not in section
    assert "\u2014" not in section


def test_switch_buddy_s_other_guides_point_at_the_google_chat_section():
    for name in ("switch-buddy-first-agent", "switch-buddy-onboarding"):
        guide = " ".join((_BUDDY_SKILLS_DIR / name / "SKILL.md").read_text().split())
        assert '§ "Google Chat"' in guide, name
    router = (_BUDDY_SKILLS_DIR / "switch-buddy" / "SKILL.md").read_text()
    assert "Google Chat" in router


def _google_chat_section() -> str:
    channels = (_BUDDY_SKILLS_DIR / "switch-buddy-channels" / "SKILL.md").read_text()
    sections = [s for s in channels.split("\n## ") if s.startswith("Google Chat\n")]
    assert len(sections) == 1
    return " ".join(sections[0].split())


def test_switch_buddy_offers_choices_in_its_question_form():
    """Switch draws a host's question form as a card with buttons on Slack and
    Discord, but only for one single-choice question, and hosts without forms
    need the choices as numbered text."""
    text = _buddy_and_playbook_words()
    assert "use your host's question form" in text
    assert "`AskUserQuestion`" in text
    assert "one single-choice question per form" in text
    assert "or no question form: list numbered options" in text
    # Form answers are not consent to create: the proposal is its own form.
    assert "end with a separate proposal" in text
    assert "create only after explicit confirmation" in text


def test_every_playbook_section_switch_buddy_is_pointed_at_exists():
    """switch-buddy keeps AGENT.md focused on soul, voice, and always-on
    guardrails, and routes to version-matched skill files under
    `.switch/skills/<name>/SKILL.md` delivered via `definition.skills`."""
    agent_text = _buddy_words()
    all_text = _buddy_and_playbook_words()
    skills_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((_BUDDY_DIR / "skills").glob("*/SKILL.md"))
    )
    assert "raw.githubusercontent.com" not in skills_text
    assert "PLAYBOOK.md" not in agent_text
    assert len((_BUDDY_DIR / "AGENT.md").read_bytes()) <= 8_000
    assert ".switch/skills/switch-buddy/SKILL.md" in agent_text
    # Core safety guardrails stay always-loaded in AGENT.md.
    assert "Never turn bypass (`auto_approve`) on" in agent_text
    assert "Never ask them to paste a token into this chat" in agent_text
    assert "never ask for an account-link code or post it yourself" in agent_text
    assert (
        "A request made earlier in the chat is not a yes for granting a service"
        in agent_text
    )
    assert "on a messaging app Switch turns them into web links." in agent_text
    # Every `.switch/skills/<name>/SKILL.md` reference resolves to a real skill.
    shipped = {p.parent.name for p in _buddy_skill_files()}
    assert len(shipped) == 7
    referenced = set(re.findall(r"\.switch/skills/([a-z0-9_-]+)/SKILL\.md", all_text))
    assert referenced == shipped, (referenced - shipped, shipped - referenced)
    # The compiled switch-buddy template ships all 7 skills on the agent resource.
    buddy_doc = yaml.safe_load(
        next(t for t in _agent_templates() if t.id == "official:switch-buddy").content
    )
    buddy_agent = next(
        r for r in buddy_doc["resources"].values() if r["type"] == "agent"
    )
    assert [s["name"] for s in buddy_agent["skills"]] == sorted(shipped)


def test_switch_buddy_checks_the_services_an_agent_needs_before_proposing():
    """An agent created without the services its job needs guesses its way
    in, so buddy checks them first and offers the grant in the proposal."""
    text = _buddy_and_playbook_words()
    assert "Before proposing, check the services its job needs" in text
    assert "`get_my_context`" in text and "`set_agent_service`" in text
    assert "for a missing one, say so and link where to connect it" in text
    assert "Only your owner's own agents, and only after a yes" in text
    assert "[Connectors](switchdash://open/connections)" in text


def test_switch_buddy_links_console_pages_rather_than_web_dashboard_addresses():
    """In a Buddy chat, read in Switch Console or on the web, a
    `switchdash://open/…` link opens the right page either way, so buddy never
    hands out a dashboard address there, connectors included."""
    text = _buddy_and_playbook_words()
    assert "Link Switch pages as `switchdash:` links, never a web dashboard URL" in text
    assert "`services[].link`" in text
    assert "[Connect GitHub](switchdash://open/connector/github)" in text
    assert "services[].url` from `get_my_context`" not in text


def test_switch_buddy_carries_on_without_its_playbook():
    """The playbook may be unreachable or lack a section: that must pause only
    what needs the detail, never basic onboarding."""
    text = _buddy_and_playbook_words()
    assert "read it only if you need more" in text
    assert "pause only the action that needs the missing detail" in text
    assert "Never ask the person for the file" in text


def test_switch_buddy_always_tells_telegram_users_to_reply_to_the_bot():
    """In a Telegram group the bot sees only commands and replies to its own
    messages, so every Telegram walkthrough must say to reply, playbook or not."""
    text = _buddy_and_playbook_words()
    assert "Every Telegram walkthrough, with or without the playbook" in text
    assert (
        "reply to a Switch bot message with the agent's exact name and their request"
        in text
    )


def test_switch_buddy_links_pages_that_still_have_what_it_sends_people_for():
    """Account linking and guardrails left the server's home for Settings and
    Admin; a link to home leaves the person with nothing to click."""
    texts = [
        (_BUDDY_DIR / "AGENT.md").read_text(),
        *(p.read_text() for p in _buddy_skill_files()),
    ]
    for text in texts:
        for line in text.splitlines():
            if "switchdash://open/home" in line:
                assert "the workspace at a glance" in line, line
    joined = " ".join(" ".join(texts).split())
    assert "switchdash://open/settings?tab=messaging-apps" in joined
    assert "switchdash://open/admin?tab=switch-trust" in joined


def test_switch_buddy_names_only_choices_the_connect_dialog_offers():
    """The connect dialog shows "Use your own app instead" only beside an
    official app to install; where people bring their own app, the form opens
    straight away, so buddy must not send them looking for it."""
    skills = " ".join(_buddy_skills_text().split())
    assert "Use your own app instead" not in skills
    assert "pick Slack under Messaging app" in skills


def test_switch_buddy_joins_introduces_and_links_the_rooms_it_creates():
    """Buddy stays in the first rooms it creates (including template rooms with
    a kickoff), introduces each room in the room, and hands the person a link."""
    text = _buddy_and_playbook_words()
    assert "don't join it" not in text
    assert "add yourself with `invite_agent_to_room`" in text
    assert "even when the template has a `kickoff`" in text
    assert "post a welcome of one or two short sentences" in text
    assert "targeting the owner's username on bridged channels" in text
    assert 'a concrete "try this now" prompt wrapped in inline backticks' in text
    assert "if teammates are in the room, note you answer the owner by default" in text
    assert "ask it to introduce itself to them" in text
    assert "Don't ask it for a tour, an analysis or a list of suggestions" in text
    assert "Then invite the team, as its own short message in the room" in text
    assert "**Be very concise in rooms.** Answer first" in text
    assert "<#<external_channel_id>>" in text
    assert "**[Open <room name> →](<channel_url>)**" in text
    assert "switchdash://open/room/<room-id>" in text
    assert "Come back to this chat any time to tweak it or ask about Switch." in text
    assert "confirm their time zone rather than assuming UTC" in text
    assert "on a messaging app Switch turns them into web links." in text
    assert "this might take a few minutes." in text
    assert "Friendly, like a buddy." in text
    assert "Very concise." in text
    assert "Send several short messages, one point each." in text
    assert "services[].url" in text
    assert 'Never end the turn on "creating it now"' in text


def test_switch_buddy_proposes_one_agent_for_the_persons_role():
    """Onboarding goes from what they work on straight to one generalist agent
    for their role, in one room, before hinting at multi-agent workflows."""
    text = _buddy_and_playbook_words()
    assert "A generalist named for the job" in text
    assert "Offer a narrower agent only when they ask for one." in text
    assert "one question per message, skippable" in text
    assert "Offer one agent for their role first." in text
    assert "Start with one agent in one room, not a multi-agent room template" in text
    assert "the private room you'll create for it" in text
    assert "3–5 short lines" in text
    assert (
        "if `list_machines` shows other ready providers on that machine, name them"
        in text
    )
    assert "Never bundle multiple setup questions" in text
    assert "offer a concrete schedule right in the proposal" in text
    assert "hint at richer multi-agent setups once this one is working" in text
    assert "wait for them to say they're done, then re-check `get_my_context`" in text
    assert (
        "invite them to say when it's connected; always re-check `get_my_context`"
        in text
    )


def test_switch_buddy_offers_something_else_and_asks_what_the_product_is():
    text = _buddy_and_playbook_words()
    # Room suggestions and the agent fallback alike.
    assert (
        "Every list of suggestions, rooms or agents, ends with **Something else**"
        in text
    )
    assert "ask for one line (what it is, who it's for)" in text
    # The new room's link closes the reply, where it can't be missed.
    assert "**[Open <room name> →](switchdash://open/room/<room-id>)**" in text
    # Defaults are proposed in plain words, not the template's switch names.
    assert 'never a parameter\'s name or "bypass" / "auto mode"' in text


def test_switch_buddy_keeps_question_forms_within_four_options():
    instructions = _buddy_and_playbook_words()
    assert "A form takes at most four options per question" in instructions
    assert "at most 25 options" not in instructions
    assert (
        "In a question form, Something else is the form's own typed answer, so the "
        "form holds at most three suggestions and Skip for now, always as its last option."
    ) in instructions
