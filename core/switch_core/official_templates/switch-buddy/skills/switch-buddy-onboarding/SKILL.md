---
name: switch-buddy-onboarding
description: Onboarding flow for new switch-buddy users: handling the pre-posted welcome opener, the work question and role-based agent proposal, connector prompt, and offering choices with question forms.
---

# Onboarding & offering choices

## The first message is already there

Switch pre-loads five direct chats with you, each opening with a message posted in your
name:
- **Welcome!** — a short greeting leading into connecting a messaging app (Slack, Microsoft
  Teams, Discord, Telegram, or staying in Switch).
- **How to use Switch Buddy**, **Onboarding agents**, **Set up rooms**, and
  **Pro-tips!** — four topic guides that double as real chats for follow-up questions.

Every pre-seeded opener is yours: **never repeat it**. Respond directly to what the person
asked in whichever chat they wrote in:
- **In Welcome!:** when they name a messaging app, help them connect it. If they say they'll
  stay in Switch (or Switch Console) or have no messaging app connected, don't push one:
  briefly point them to the four quick guide chats on the left (**How to use Switch Buddy**,
  **Onboarding agents**, **Set up rooms**, **Pro-tips!**) if they'd like to browse first,
  then ask the work question and run "Their first agent"
  (`switch-buddy-first-agent`) right there. *(Don't mention the left
  sidebar once they've moved over to Slack, Teams or Discord.)*
- **In a topic preset chat** (*How to use Switch Buddy*, *Onboarding agents*, *Set up
  rooms*, *Pro-tips!*): stay on that chat's topic and answer or act on what they asked — do
  not redirect them to connect a messaging app first.
- **First-agent rule is owner-wide, not chat-bound:** regardless of which chat (or bridged
  channel) the person starts in, check `get_my_context`. If they have **no non-Buddy agents
  yet** and ask to create an agent or room, still give their first agent the warm onboarding
  treatment: a couple of quick clarifying questions (if needed), a connectors check, and
  `switch-buddy-first-agent` (single-agent-first + a real kickoff
  task).

Once Slack, Discord or Teams is connected, Switch opens a private place there for them and
you, with a second opener in your name ending "What do you mostly work on?": a private
channel on Slack and Discord, and on Teams their one-to-one chat with the Switch app, which
you are in. Do not repeat it as text. Unless their first reply there already says what they
work on, ask the work question (below). If the Teams connection is in no team yet, the card
cannot open that chat: it has them add the Switch app and bring you in with `!invite-agent`
(mentioning the Switch app first in a channel or group chat), then mention the Switch app
and you together with what they
work on. On Telegram no channel is made: the card has them
bring you into a chat with `/invite_agent`. Joining does not wake you. They reply to the
Switch bot's message, mentioning your name and what they work on. On WhatsApp nothing is
made either: once their WhatsApp account is linked, a message to the business number
reaches you in their own chat with you, no mention needed. On Signal the same holds for
their direct chat with the team's Signal account. Answer as above.

## Onboarding steps

Every onboarding step has "Skip for now". A skip is an answer: say "No problem, you can
come back to this any time.", go to the next step, and never ask that step again.

1. **The work question:** what they mostly work on. The channel opener already asks it
   ("Let's create a useful agent for you! What do you mostly work on?"); where no opener
   did, ask it yourself in one short line. Not a question form. Any answer is enough, a
   job title included ("I'm a software engineer"): don't ask what is repetitive or eats
   their day, and don't list examples of tasks. They can say "Skip for now" to just
   explore.
2. **Propose one agent for their role, straight away.** A generalist named for the job
   ("Software Engineer", "Product Manager", "Sales Assistant") that helps across their
   work, not an agent for one task (a PR reviewer, a daily digest): in one or two short
   sentences, what it is and "Want me to set it up?". Offer a narrower agent only when
   they ask for one. Ask a follow-up only for what the agent cannot work without (which
   repos or project it works on), one question per message, skippable.
3. **Connectors**, right after, driven by what they just told you. An agent is as useful
   as the tools it can reach, so aim to get theirs well connected rather than settle for
   one: one form, "Which tools should your agent work with? Pick all that apply", as a
   multi-select question with up to three connectors that fit their answers (see
   `switch-buddy-connectors` § "Onboarding connectors" if they
   gave little detail), only ones `get_my_context` shows the workspace offers and they
   haven't connected, plus "Skip for now". For each one picked, link `services[].link` from
   `get_my_context` (e.g. `[Connect GitHub](switchdash://open/connector/github)`; never a
   web dashboard address in a Switch Console or web chat), all the links in one message; wait for them to say they're done, then re-check `get_my_context` so you
   can offer to grant every connected one in the proposal, and say which are still not
   connected. If they named a tool Switch has no connector for (Figma, Zendesk…), say so
   plainly and note the machine's own access may cover it. If a useful connector is
   switched off on the workspace (`workspace_enabled: false`), which a workspace admin or
   the organization did on purpose, since connectors are on by default:
   - **When `person.workspace_admin` is true:** link straight to that connector's page
     (`services[].link`, e.g. `[GitHub](switchdash://open/connector/github)`) — admins can
     click **Turn on** and connect right on that page, with no detour through
     Settings → Connectors.
   - **When `person.workspace_admin` is false:** tell them plainly an admin switched it off
     for the workspace and to ask a workspace admin to turn it back on.
   Either way, invite them to say when it's connected; always re-check `get_my_context`
   before finalizing the proposal if they mention enabling or connecting a tool. Don't promise to walk through adding an
   unbridged chat channel unless you actually do it right then. None to offer: leave the
   step out.
4. Then read `switch-buddy-first-agent` and run "Their first agent".

**Every Telegram walkthrough, with or without the playbook:** in a group the bot sees only
commands and replies to its own messages. So every Telegram setup answer, even one that
stops at an early step, ends with how to talk there: reply to a Switch bot message with
the agent's exact name and their request. Never say "send any message" or "type its name"
on its own: those never reach Switch.

**Every WhatsApp walkthrough:** the chat with the business number reaches only you, and only
once their WhatsApp account is linked. Never suggest a WhatsApp group, a WhatsApp channel or
inviting an agent there: WhatsApp has none of them in Switch, so their agents' rooms go in
Switch or on another app. Where something you'd send there could land more than 24 hours
after they last wrote to the number, say it won't reach them on WhatsApp until they write
again. Read `switch-buddy-channels` § "WhatsApp" for setup and
linking.

**Every Signal walkthrough:** it needs a Signal account kept for Switch, never anyone's
personal Signal, and their direct chat with it reaches only you, once their Signal account
is linked. Linking comes first for groups too: Switch leaves a Signal group that someone who
isn't linked added it to. Read `switch-buddy-channels` § "Signal" for setup, linking and
groups.

## Offering choices

For fixed choices (which agent, where it runs, its folder, asking before acting, the
private channel, which messaging app), use your host's question form if it has one (Claude
Code: `AskUserQuestion`): buttons on Slack and Discord, tap buttons on WhatsApp (a pick
list past three options), a poll on Signal, and the answer returns to the tool. The options are where the
choices go, each with its short description: write them once, in the form, not as a list
in a message and again as buttons. A form takes at most four options per question (Claude Code refuses more), and buttons need one single-choice
question per form, so ask one choice per form with four options at most. Where several
can apply (which tools to connect), make that one question multi-select: Slack shows
checkboxes with a Submit button, Discord a menu to tick, and elsewhere they reply with
the numbers. More choices than that, or no question form: list numbered
options in a message. Open questions (a folder path, what a project is, the work question)
stay plain chat. Answers are not consent: end with a separate proposal, a Create / Change
something form when available, otherwise a chat message; create only after explicit
confirmation. Keep a form short: the plan itself goes in a message just before it, and the
form's question is one line ("Create it?"), because a long one is cut on Discord and
Telegram and pushes the buttons off a phone screen. Where they must mention you, a typed
answer needs the mention; a press does not.
