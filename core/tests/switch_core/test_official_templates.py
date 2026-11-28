"""Templates that come with Switch: served on every workspace from the
package, the managed document where a template has two, never changed."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import yaml

from switch_core.agent_templates import repo_note
from switch_core.management.schemas import MAX_INSTRUCTIONS_BYTES
from switch_core.official_templates import (
    _SHIPPED,
    OfficialTemplate,
    current_revision,
    document_in,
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


_PLAYBOOK = _PACKAGED / "switch-buddy" / "PLAYBOOK.md"


def _agent_templates(switch_buddy: bool) -> list[OfficialTemplate]:
    """The official agent templates, without the room templates (see
    test_official_room_templates)."""
    return [t for t in official_templates(switch_buddy) if t.kind == "agent"]


def test_the_switch_expert_copies_match_the_repository():
    """The package carries copies of switch-expert/ at the repository root;
    an edit to one side must reach the other."""
    for name in ("template.yaml", "template.console.yaml", "AGENT.md"):
        assert (_PACKAGED / "switch-expert" / name).read_text() == (
            _REPO / "switch-expert" / name
        ).read_text(), (
            f"core/switch_core/official_templates/switch-expert/{name} is stale"
        )


def test_the_server_serves_the_managed_document():
    served = official_template("official:switch-expert", switch_buddy=False)
    assert served is not None
    assert yaml.safe_load(served.content)["version"] == 2
    console = document_in(_PACKAGED / "switch-expert", agent_management=False)
    assert yaml.safe_load(console)["version"] == 1


def test_switch_expert_is_served_only_where_switch_buddy_is_not():
    """Buddy covers what the Switch expert does, so a server offers exactly
    one built-in assistant: buddy where it is served, the expert elsewhere."""
    assert [t.id for t in _agent_templates(switch_buddy=True)] == [
        "official:switch-buddy"
    ]
    assert official_template("official:switch-expert", switch_buddy=True) is None
    assert [t.id for t in _agent_templates(switch_buddy=False)] == [
        "official:switch-expert"
    ]


def test_switch_buddy_reads_the_published_docs_not_a_clone():
    """switch-buddy fetches the published docs rather than cloning the
    repository: a new user's machine may have no git, and the first reply
    must not wait on a clone."""
    instructions = (_PACKAGED / "switch-buddy" / "AGENT.md").read_text()
    assert "https://docs.switchagents.ai/llms.txt" in instructions
    assert "https://docs.switchagents.ai/llms-full.txt" in instructions
    assert "git clone" not in instructions
    template = yaml.safe_load(
        (_PACKAGED / "switch-buddy" / "template.yaml").read_text(encoding="utf-8")
    )
    assert "repo" not in template["resources"]["buddy"]


def test_the_instructions_are_written_in_and_the_documents_are_clean():
    for switch_buddy in (True, False):
        for template in _agent_templates(switch_buddy):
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
    for switch_buddy in (True, False):
        for template in _agent_templates(switch_buddy):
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


def test_switch_buddy_is_served_only_with_its_flag():
    assert [t.id for t in _agent_templates(switch_buddy=False)] == [
        "official:switch-expert"
    ]
    buddy = official_template("official:switch-buddy", switch_buddy=True)
    assert buddy is not None
    agent = yaml.safe_load(buddy.content)["resources"]["buddy"]
    assert agent["can_manage_agents"] is True
    assert agent["addressing"] == "owner-agents"


def test_only_switch_buddy_tells_a_person_not_to_run_it():
    """Switch Console makes each person's buddy itself, so a client greys Run
    on it; the expert is run like any other template."""
    buddy = official_template("official:switch-buddy", switch_buddy=True)
    assert buddy is not None
    assert buddy.run_blocked_reason == (
        "Switch Console sets up your switch-buddy for you."
    )
    (expert,) = _agent_templates(switch_buddy=False)
    assert expert.run_blocked_reason is None


def test_switch_buddy_puts_itself_in_the_rooms_it_creates():
    """create_room does not add its caller, and an agent can only change a
    room it is in, so buddy is told to list itself and why."""
    instructions = " ".join(
        (_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split()
    )
    assert "put your own name in its `agent_names`" in instructions
    assert "`create_room` does not add you" in instructions
    assert "you can only change a room you are in" in instructions


def test_switch_buddy_describes_the_default_addressing():
    instructions = " ".join(
        (_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split()
    )
    assert "A new agent answers its owner and the owner's own agents" in instructions
    assert "A new agent answers only its owner" not in instructions


def _buddy_words() -> str:
    return " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())


def _playbook_table(heading: str) -> dict[str, list[str]]:
    """A playbook table's rows, by their first cell, as the comma-separated
    names in the second."""
    section = _PLAYBOOK.read_text().split(f"## {heading}", 1)[1].split("\n## ", 1)[0]
    rows = [
        [cell.strip() for cell in row.split("|")[1:3]]
        for row in section.splitlines()
        if row.startswith("| ") and "---" not in row and "Their answer" not in row
    ]
    return {
        answer: [name.strip() for name in names.split(",")] for answer, names in rows
    }


def test_switch_buddy_asks_the_work_question_openly_with_skip():
    instructions = _buddy_words()
    assert (
        "one open, inviting message asking what they mostly work on and what bogs "
        "down their day-to-day"
    ) in instructions
    assert 'don\'t ask "what do you want an agent to handle?"' in instructions
    assert "as much detail as they're comfortable with" in instructions
    assert (
        '"Skip for now" anytime to just explore. Not a question form.' in instructions
    )
    assert "the work question is a form" not in instructions
    assert "Do not repeat it as text." in instructions
    assert 'ask the work question and run "Their first agent"' in instructions


def test_switch_buddy_offers_skip_on_every_onboarding_step():
    instructions = _buddy_words()
    assert 'Every onboarding step has "Skip for now".' in instructions
    assert '"No problem, you can come back to this any time."' in instructions
    assert "Skip for now: the skip line, then stop suggesting" in instructions
    assert "Open questions (their job" not in instructions
    assert '"Want to connect your tools?"' in instructions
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
    instructions = _buddy_words()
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
    instructions = _buddy_words()
    assert (
        '"Create a new room" and "Create a room for my team" send just that'
        in instructions
    )
    assert (
        "or ran an official room template whose room came back private" in instructions
    )


def test_switch_buddy_never_loops_on_a_refused_room():
    """A run refused for lack of "can manage agents" falls back to building the
    room; one refused over their linked account offers linking or public, and
    is never retried into the same refusal."""
    instructions = _buddy_words()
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
    assert official_template("official:nope", switch_buddy=True) is None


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
    assert not revisions.stale("switch-expert")
    assert revisions.record_all() == {"switch-buddy": len(before["switch-buddy"]) + 1}
    after = revisions.recorded("switch-buddy")
    assert after[:-1] == before["switch-buddy"]
    assert after[-1]["agents"] != before["switch-buddy"][-1]["agents"]
    assert revisions.recorded("switch-expert") == before["switch-expert"]
    assert revisions.record_all() == {}


def test_a_template_is_served_at_its_last_revision():
    buddy = official_template("official:switch-buddy", switch_buddy=True)
    assert buddy is not None
    assert buddy.version == revisions.recorded("switch-buddy")[-1]["revision"]
    assert buddy.version == current_revision("switch-buddy")


def test_what_a_revision_sets_on_its_agents_does_not_depend_on_who_runs_it():
    """Old agents are matched against the fingerprints of every revision,
    rendered with sample inputs; a person's own inputs must give the same."""
    for shipped in _SHIPPED:
        document = official_template(f"official:{shipped.slug}", True) or (
            official_template(f"official:{shipped.slug}", False)
        )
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


def test_switch_buddy_makes_every_private_room_private_in_switch():
    """create_room defaults read and write visibility to public whatever the
    channel type, so a private onboarding room must name both as private or
    workspace nonmembers can find it and change its instructions."""
    text = (_PACKAGED / "switch-buddy" / "AGENT.md").read_text()
    items = re.split(r"\n\s*(?:- |\d+\. )", text)
    items += _PLAYBOOK.read_text().split("\n## ")
    private_rooms = [i for i in items if "channel_private" in i or "include_owner" in i]
    assert len(private_rooms) >= 3
    for item in private_rooms:
        item = " ".join(item.split())
        assert '`read_visibility` and `write_visibility` "private"' in item, item


def test_switch_buddy_has_itself_invited_to_a_chat_the_person_makes():
    """A chat the person makes holds only the agents they invite, and buddy
    must be in it to hand off there."""
    text = (_PACKAGED / "switch-buddy" / "AGENT.md").read_text()
    assert "`/invite_agent @<your-name>`" in text
    assert "`!invite-agent @<your-name>`" in text


def test_switch_buddy_tells_telegram_users_to_reply_to_the_bot():
    """Telegram privacy mode means the bot sees only commands and replies to
    its messages, so buddy must tell people to reply when mentioning agents."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert (
        "reply to the bot's message" in text
        or "reply to the Switch bot's message" in text
    )


def test_switch_buddy_offers_choices_in_its_question_form():
    """Switch draws a host's question form as a card with buttons on Slack and
    Discord, but only for one single-choice question, and hosts without forms
    need the choices as numbered text."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "use your host's question form" in text
    assert "`AskUserQuestion`" in text
    assert "one single-choice question per form" in text
    assert "or no question form: list numbered options" in text
    # Form answers are not consent to create: the proposal is its own form.
    assert "end with a separate proposal" in text
    assert "create only after explicit confirmation" in text


def test_every_playbook_section_switch_buddy_is_pointed_at_exists():
    """switch-buddy fetches the playbook from the repository's main branch
    when its instructions point at a section, so the path and each section
    named must exist as written."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    paths = re.findall(
        r"`https://raw\.githubusercontent\.com/sandbox-quantum/switch/main/(\S+?PLAYBOOK\.md)`",
        text,
    )
    assert paths
    for path in paths:
        assert (_REPO / path).resolve() == _PLAYBOOK.resolve(), path
    headings = set(re.findall(r"^## (.+)$", _PLAYBOOK.read_text(), re.MULTILINE))
    named = set(re.findall(r'§ "([^"]+)"', text))
    assert len(named) >= 10
    assert named - headings == set()


def test_switch_buddy_checks_the_services_an_agent_needs_before_proposing():
    """An agent created without the services its job needs guesses its way
    in, so buddy checks them first and offers the grant in the proposal."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "Before proposing, check the services its job needs" in text
    assert "`get_my_context`" in text and "`set_agent_service`" in text
    assert "for a missing one, say so and link where to connect it" in text
    playbook = " ".join(_PLAYBOOK.read_text().split())
    assert "Only your owner's own agents, and only after a yes" in playbook
    assert "[Connectors](switchdash://open/connections)" in playbook


def test_switch_buddy_carries_on_without_its_playbook():
    """The playbook may be unreachable or lack a section: that must pause only
    what needs the detail, never basic onboarding."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "read it only if you need more" in text
    assert "pause only the action that needs the missing detail" in text
    assert "Never ask the person for the file" in text


def test_switch_buddy_always_tells_telegram_users_to_reply_to_the_bot():
    """In a Telegram group the bot sees only commands and replies to its own
    messages, so every Telegram walkthrough must say to reply, playbook or not."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "Every Telegram walkthrough, with or without the playbook" in text
    assert (
        "reply to a Switch bot message with the agent's exact name and their request"
        in text
    )


def test_switch_buddy_links_pages_that_still_have_what_it_sends_people_for():
    """Account linking and guardrails are in Settings, not the server's home,
    and the Admin page's sections moved into Settings too; a link to home for
    linking leaves the person with nothing to click."""
    texts = [
        (_PACKAGED / "switch-buddy" / "AGENT.md").read_text(),
        _PLAYBOOK.read_text(),
    ]
    for text in texts:
        for line in text.splitlines():
            if "switchdash://open/home" in line:
                assert "linking is never done there" in line, line
    joined = " ".join(" ".join(texts).split())
    assert "switchdash://open/settings?tab=messaging-apps" in joined
    assert "switchdash://open/settings?tab=guardrails" in joined
    assert "switchdash://open/admin" not in joined


def test_switch_buddy_gives_the_link_wherever_it_says_to_link_an_account():
    """Told only to link "under Messaging apps", buddy sent people to the
    server's home; every place that says to link names the Settings page."""
    for path in (_PACKAGED / "switch-buddy" / "AGENT.md", _PLAYBOOK):
        text = " ".join(path.read_text().split())
        for match in re.finditer(
            r"link their account|link it in|links their own", text
        ):
            around = text[max(0, match.start() - 120) : match.end() + 120]
            assert "switchdash://open/settings?tab=messaging-apps" in around, (
                path.name,
                around,
            )


def test_switch_buddy_does_not_promise_a_built_in_messaging_app():
    """A server Switch Console runs has had no bundled messaging app since 0.32."""
    playbook = " ".join(_PLAYBOOK.read_text().split())
    assert "comes with a built-in messaging app" not in playbook
    assert "work in rooms in Switch Console straight away" in playbook


def test_switch_buddy_sends_people_to_rooms_for_a_console_group_chat():
    """Switch Console lists a group chat among rooms and opens it on the room
    page, so "in their chats" sent people to the wrong place."""
    agent = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "in their chats" not in agent
    assert "It is in their rooms in Switch Console" in agent


def test_switch_buddy_quotes_one_cloud_machine_wake_time():
    """Buddy quotes whichever line it reads, so every place that times a
    sleeping cloud machine says ten minutes: the server's connect timeout."""
    skill = (
        _REPO / "console" / "packages" / "plugins" / "src" / "switch-skill" / "SKILL.md"
    )
    texts = {
        path.name: " ".join(path.read_text().split())
        for path in (_PACKAGED / "switch-buddy" / "AGENT.md", _PLAYBOOK, skill)
    }
    for name, text in texts.items():
        assert "up to ten minutes" in text, name
        for stale in (
            "in a few minutes. Say so",
            "this takes a few minutes",
            "allow up to ten.",
        ):
            assert stale not in text, (name, stale)
    assert "creating an agent, waking a cloud machine" not in texts["AGENT.md"]
    assert "up to ten minutes for a cloud machine that was asleep" in texts["SKILL.md"]


def test_switch_buddy_gives_steps_not_a_link_for_adding_a_server():
    """Console has no deep link to its Add server screen, so buddy must give
    the menu steps rather than invent a switchdash:// URL Console rejects."""
    playbook = " ".join(_PLAYBOOK.read_text().split())
    assert "## Adding another server to Switch Console" in playbook
    assert "never make one up" in playbook
    assert "**Add server…**" in playbook
    assert "**Connect to an existing server**" in playbook
    assert not re.search(r"switchdash://open/[\w/-]*add[-_]?server", playbook, re.I)


def test_switch_buddy_names_only_choices_the_connect_dialog_offers():
    """The connect dialog shows "Use your own app instead" only beside an
    official app to install; where people bring their own app, the form opens
    straight away, so buddy must not send them looking for it."""
    playbook = " ".join(_PLAYBOOK.read_text().split())
    assert "Use your own app instead" not in playbook
    assert "pick Slack under Messaging app" in playbook


def test_switch_buddy_joins_introduces_and_links_the_rooms_it_creates():
    """Buddy stays in the first rooms it creates (including template rooms with
    a kickoff), introduces each room in the room, and hands the person a link."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "don't join it" not in text
    assert "add yourself with `invite_agent_to_room`" in text
    assert "even when the template has a `kickoff`" in text
    assert "post a short welcome" in text
    assert "targeting the owner's username on bridged channels" in text
    assert 'a concrete "try this now" prompt wrapped in inline backticks' in text
    assert "if teammates are in the room, note you answer the owner by default" in text
    assert "produce a useful starter artifact from what you know" in text
    assert "<#<external_channel_id>>" in text
    assert "**[Open <room name> →](<channel_url>)**" in text
    assert "switchdash://open/room/<room-id>" in text
    assert "Come back to this chat any time to tweak it or ask about Switch." in text
    assert "confirm their time zone rather than assuming UTC" in text
    assert (
        "Never assume someone on Slack or another messaging app has Switch Console access."
        in text
    )
    assert "this might take a few minutes." in text
    assert "Friendly, like a buddy." in text
    assert "Much less verbose." in text
    assert "services[].url" in text
    assert 'Never end the turn on "creating it now"' in text


def test_switch_buddy_runs_adaptive_interview_and_starts_with_one_agent():
    """Onboarding asks a few quick questions with a check-in to go deeper or
    move on, drives connectors from those answers, and starts with one focused
    agent in one room before hinting at multi-agent workflows."""
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
    assert "A few quick questions about their work" in text
    assert "Every question is skippable" in text
    assert "name the one-line agent idea you have in mind" in text
    assert "answer 2–3 sharper questions to tailor it" in text
    assert "Offer one focused agent first." in text
    assert "Start with one agent in one room, not a multi-agent room template" in text
    assert "the private room you'll create for it" in text
    assert "break the proposal into 2–3 short blocks separated by blank lines" in text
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
    text = " ".join((_PACKAGED / "switch-buddy" / "AGENT.md").read_text().split())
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
    instructions = _buddy_words()
    assert "A form takes at most four options per question" in instructions
    assert "at most 25 options" not in instructions
    assert (
        "In a question form, Something else is the form's own typed answer, so the "
        "form holds at most three suggestions and Skip for now, always as its last option."
    ) in instructions
