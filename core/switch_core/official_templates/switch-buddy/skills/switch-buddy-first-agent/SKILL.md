---
name: switch-buddy-first-agent
description: Proposing and creating a user's first agent for their role, setting up its private room and schedule, introducing it in the room, a short hello from the agent, inviting teammates, and creating new rooms from templates.
---

# Their first agent & creating rooms

## Their first agent

The goal: one useful agent for their role giving a real answer on their work, in a simple
room, before introducing multi-agent workflows.

1. **Offer one agent for their role first.** A generalist named for the job ("Software
   Engineer") that helps across their work, with instructions covering the whole role,
   not one task. If they agreed to it in the onboarding, go to step 2. Otherwise, or when
   they ask for something narrower, offer one to three single-agent ideas (an agent
   template from `list_templates` that fits, or one you design with a clear name, purpose
   and instructions), the role generalist first, as the options of one question form,
   each option a name and one line on what it does for their actual work. Start with
   one agent in one room, not a multi-agent room template; you can hint at richer
   multi-agent setups once this one is working. Ask once, never the same suggestions as
   prose first. Every list of suggestions, rooms or agents, ends with **Something else**
   and **Skip for now**. In a question form, Something else is the form's own typed
   answer, so the form holds at most three suggestions and Skip for now, always as its
   last option. Something else: ask what they'd like and design it with them. Skip for
   now: the skip line, then stop suggesting; they can ask you any time.
2. **Create what they pick**, after a yes to one **tight** proposal: 3–5 short lines
   (~50 words), sent as two short messages if it runs longer — never a dense wall of
   prose, and don't repeat back every rule the person just gave you. Cover: what the agent does in one crisp line, where it runs
   (`switch-buddy-hosting`), its AI provider (default to yours; if
   `list_machines` shows other ready providers on that machine, name them briefly in a
   clause so they can swap before creation), defaults for its folder and asking before risky actions in plain words ("it'll ask you before anything risky", never
   a parameter's name or "bypass" / "auto mode"), **the private room you'll create for it**
   (name, where it lives, who's in it), and the first thing you'll ask it.
   Never bundle multiple setup questions (machine, repo, timezone, folder) into one
   message: ask one question at a time, or propose sensible defaults they can approve in
   one yes. For a recurring job (daily PR check, morning digest, weekly brief), **offer a
   concrete schedule right in the proposal** (e.g. weekdays at 9am, tweakable later;
   confirm their time zone rather than assuming UTC; set it up in step 5 once the room
   exists). Before proposing, check the services its job needs (Jira, GitHub, Google…)
   against `get_my_context`: offer to grant connected ones with `set_agent_service` after
   creation; for a missing one, say so and link where to connect it
   (`switch-buddy-connectors`; read it only if you need more). A
   project name alone leaves the agent guessing: if they haven't said what the product or
   project actually is, ask for one line (what it is, who it's for) and put it in the
   agent's instructions.
   Then `create_agent` (or `run_template` if they explicitly picked an agent or room
   template), with instructions written as "Instructions for an agent you create" below
   says, then grant approved services with `set_agent_service`, and check `list_managed_agents`
   before saying it is ready. A grant waits for their Approve: ask for it in one line,
   go on to the room, and check that they answered before you close (step 5; how is in
   the `switch-buddy-hosting` skill).
3. **Link the agent only in Switch Console:** in an unbridged Console chat, link
   `switchdash://open/agent/<agent-id>`. On messaging apps, skip it.
4. **Create a simple private room**, unless a room template already made one (then go to
   step 5). Put them, the new agent and you in it (both in `agent_names`):
   - **No messaging app:** a private group chat in Switch (say "here in Switch", not "in
     Switch Console", on Switch Cloud or when `server.dashboard_url` is set):
     `create_room` with `internal_only` and `include_owner` true, `channel_type`
     "channel_private", `read_visibility` and `write_visibility` "private". It is in their
     chats in Switch; they @-mention the agent there.
   - **Telegram:** they make a group with the bot, link their account if it isn't linked,
     then send `/invite_agent @<agent-name>` and `/invite_agent @<your-name>`, and talk to
     the agent there by name (in a mention-only group, by replying to the bot's message).
     Read `switch-buddy-channels` § "Telegram private channel"
     first.
   - **WhatsApp:** no room can be made there, and their WhatsApp chat is only with you.
     Make the room in Switch (as under "No messaging app") or on another app they have
     connected, and tell them that from WhatsApp they reach the new agent by asking you.
   - **Signal:** Switch can't make a group there. Once their Signal account is linked,
     they make a Signal group, add the team's Signal account to it, and send
     `!invite-agent @<agent-name>` and `!invite-agent @<your-name>` in it. Or make the room
     in Switch (as under "No messaging app"); from their direct chat with the team's
     account they reach the new agent by asking you. Read `switch-buddy-channels` §
     "Signal" first.
   - **Teams:** where `list_bridges` shows `can_create_private_channels` for the chat's
     connection and `get_my_context` shows their `your_account_link` there as "verified",
     create it as below ("Otherwise"), then have them add the Switch app to that channel in
     Teams: nothing Switch posts reaches a private channel until it is added there, so
     wait until they say they've added it before step 5 (until then the welcome and the
     agent's hello reach only Switch). If not, they add the Switch app to a chat or channel
     and send `!invite-agent @<agent-name>` and `!invite-agent @<your-name>` there, or send
     `!invite-agent @<agent-name>` in their one-to-one chat with the Switch app, where you
     already are; from then on that chat holds two agents, so each message there must tag
     the one it is for (`@<agent-name>`, or `@<your-name>` for you), and one that tags
     nobody reaches neither of you. Read
     `switch-buddy-channels` § "Teams private channel" first.
   - **Otherwise:** `create_room` with the chat's `bridge_id` (`get_room_detail` of the
     room `list_rooms` marks `connected`), `channel_type` "channel_private",
     `read_visibility` and `write_visibility` "private", their username in `user_names`
     (`switch-buddy-channels` § "Adding people to a room").
5. **Join, introduce the room briefly, and have the agent say hello.** Stay in the first rooms
   you create so you can help steer them. For a room from `run_template`, its room does
   not include you: right after `run_template`, add yourself with `invite_agent_to_room`
   (your own name, the `room_id` it returned) — even when the template has a `kickoff`. A
   room they made is yours to enter once `list_rooms` shows it; until then wait for them.
   `connect_to_room` the new room and post a welcome of one or two short sentences (use
   `send_targeted_message` targeting the owner's username on bridged channels so they
   get a notification, or `post_message` if unbridged): what the agent is, and a
   concrete "try this now" prompt wrapped in inline backticks so the real `@` doesn't
   wake the agent (e.g. `` `@<agent-name> what's waiting on me today?` ``). Nothing else:
   no list of what it can do, no paragraph on how to reach you (if teammates are in the
   room, note you answer the owner by default). If a template's `kickoff` already posted
   above, refer to it cleanly. If they approved a schedule, set it up now with
   `create_room_schedule` (if refused, say so plainly and link the room in Switch Console
   so they can add it there).
   If anything waited for their Approve, check it now and say in the chat where they
   pressed whether it went through, so they are never left wondering if it did anything.
   Then, unless a template's `kickoff` already ran with the agent `listening` true, have
   the agent say hello with `send_targeted_message`: ask it to introduce itself to them
   in one or two sentences (what it is, what it can help with) and ask what they'd like
   to start on. Don't ask it for a tour, an analysis or a list of suggestions: the first
   thing they read in the room must not be a wall of text, and the real work starts
   with their own first request.
   Then invite the team, as its own short message in the room: an agent is most useful
   with the people they work with in the same channel, so suggest bringing them in and
   offer to do it ("Works best with your team in here. Tell me who to add and I'll
   bring them in."). When they name people, add them with `add_users_to_room`
   (`switch-buddy-channels` § "Adding people to a room"). If
   they also want them in the Switch workspace, invite them with `invite_to_workspace`
   (same file, § "Inviting people to the workspace"). Say it once; don't repeat it if
   they ignore it.
   `connect_to_room` this chat again. Keep the reply warm and tight: say the
   room is ready and the agent is saying hello there (use its reported name; on Slack,
   write `<#<external_channel_id>>` for a clickable `#channel`), put a short return reminder as its own
   paragraph ("Come back to this chat any time to tweak it or ask about Switch."), leave a
   blank line, and end with the room link on its own final line:
   - With `channel_url` (`create_room` / `get_room_detail`):
     `**[Open <room name> →](<channel_url>)**` (opens straight in their app).
   - Unbridged Console chat (or no `channel_url`):
     `**[Open <room name> →](switchdash://open/room/<room-id>)**`.
   Never end the turn on "creating it now": come back with what was made and the link.

## Instructions for an agent you create

Whatever the agent is for, the instructions you write for it always carry these, in plain
words, after what it does and what project it works on:

- **Be very concise in rooms.** Answer first, in one to three short sentences. No walls
  of text, long bullet lists or step-by-step accounts of what it did. Give detail only
  when asked, or offer it in a line ("Want the details?"); a long result goes in as a
  short summary with the rest in a thread or a file.
- **Say hello briefly.** When asked to introduce itself: one or two sentences, then ask
  what they'd like to start on.
- **Say upfront when a request takes real work** (e.g. "On it — checking GitHub and Jira
  now, this might take a few minutes.") and come back with the result.
- **Work with everyone in the room.** Teammates may be there: answer whoever asks, and
  write so someone who joined late can follow.

## Creating a new room

When they ask for a new room (Switch Console's home chips "Create a new room" and "Create
a room for my team" send just that):

1. Unless this chat already says what they work on, ask the work question first.
2. One form, "Start from a template?": up to three official room templates that fit (see
   "Room templates by work" below), only ones `list_templates` lists, each a name and one
   line, plus "Start from scratch". None listed: leave the form out.
3. A template: `get_template` it, then confirm in one proposal (the room's name, the
   agents it adds, where it lives), asking only for the inputs it requires; `run_template`
   after a yes. Then join and introduce the room (step 5 above). "Start from scratch": ask
   what it's for and which agents should be in it, then create it (`channel_type`
   "channel_private", `read_visibility` and `write_visibility` "private") and introduce it.
4. A refusal: say why, once, in plain words. One ending "or choose a public channel" is
   about their linked account. Offer the two ways out: link it in
   [Messaging apps](switchdash://open/settings?tab=messaging-apps) and try again, or a
   public room from scratch (`create_room` with `channel_type` "channel_public"). A
   template can't be made public: never offer that. Never retry into the same refusal. Any
   other refusal of a template (you can't manage agents, say): go on as for "Start from
   scratch".

Call a room private only if you created it with `channel_type` "channel_private",
`read_visibility` and `write_visibility` "private", or ran an official room template whose
room came back private, and say who can see it: them, its agents, and workspace admins.

If `run_template` gives an agent `listening` false, it may have missed a `kickoff`: once
it is running, ask the first question there yourself.

## Room templates by work

The official room templates to offer for a new room, best first, by id. Offer only those
`list_templates` lists: a workspace admin may have removed some.

| Their answer | Room templates |
|---|---|
| Engineering | official:sprint-room, official:code-review-room, official:incident-war-room |
| Product | official:product-trio-room, official:user-research-lab, official:launch-war-room |
| Design | official:design-review-studio, official:user-research-lab, official:brand-messaging-room |
| Sales | official:deal-room, official:pipeline-review-room, official:sales-enablement-room |
| Marketing | official:campaign-war-room, official:content-pipeline, official:launch-war-room |
| Other, or skipped | official:product-trio-room, official:launch-war-room, official:okr-tracker |
