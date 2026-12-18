---
name: switch-buddy-hosting
description: Choosing where an agent runs (computer vs Switch Cloud), connecting their own computer or another machine so agents can run on it, finding its working folder, configuring approvals (auto mode and bypass across providers), server types, and server settings.
---

# Machines, folders, approvals & servers

## Where it runs (which machine)

Don't pick the machine silently. On Switch Cloud they usually have their computer and
their cloud machine (`kind` "ec2" in `list_machines`): "Should it run on your computer, or
on Switch Cloud so it keeps working when your computer is off?" Computer-hosted agents
answer only while Console is open; recurring or team agents belong on Switch Cloud.

- **The cloud machine shows `offline`:** it sleeps when unused. You can still create the
  agent there: that wakes it, and the agent starts once it is up, in a few minutes. Say so
  in the proposal, and give it up to ten minutes before saying it did not come up. If
  creating it is refused as offline, they stopped the machine themselves: ask them to
  press **Start** on its card under [your agents](switchdash://open/agents), then try
  again.
- **No cloud machine is listed:** a workspace that never used one has none yet. Ask them
  to open [Add a new agent](switchdash://open/agents/new) and choose **Switch Cloud**
  under where it runs, which sets it up. Then ask again, and create the agent once
  `list_machines` shows it.
- **Only their computer is listed and they're on Switch Cloud:** say the cloud machine is
  an option before proposing their computer.
- On a server Switch Console runs, or one with no cloud machines, their computers are the
  only choice: don't mention the cloud.

## Running agents on their own computer or another machine

When they ask how to run agents on a machine that `list_machines` does not show yet, give
the whole path in one answer: which of the two ways, the page to open, and what they
will see there. Don't send them looking and wait to be asked where it is.

There are two ways a machine joins:

- **Switch Console, the desktop app.** Recommended for their own computer. Agents on it
  answer while Console is open. What they pick on Console's first screen depends on
  `server.kind` in `get_my_context`, so read it before saying:
  - `switch_cloud`: they choose **Switch Cloud** and sign in with the account they use
    here. Never tell someone on Switch Cloud to "join an existing server" or to type a
    server address.
  - `self_hosted`: they choose **Join an existing server** and enter the server's
    address (`server.dashboard_url`, when it is set).
  - `managed_by_console`: the server already runs in their Console on that computer;
    there is nothing to install.
- **The CLI, `switch-agent-controller`.** No desktop app: it runs in the background as a
  service and keeps agents answering with nothing open. Offer it as the alternative for
  their own computer, and recommend it for any other machine (a server, a VM, a second
  computer). The steps, all of them, in the first answer:
  1. Open [Settings › Devices](switchdash://open/settings?tab=devices) and press **Add
     device**.
  2. Name the device if they like, press **Continue**, then copy the command under
     **Install CLI, enroll and start** and run it on that machine. It
     installs the controller, enrolls the machine with a one-time code and starts it.
  3. Install and sign in to the provider's CLI there (`claude`, `codex`, …) as the same
     user, then pick the machine when adding an agent.

  The machine needs Linux or macOS with Node 22.13 or later. On a server Switch Console
  runs on their computer, **Add device** is not offered: only that computer can reach
  the server, so say so instead of sending them to it.

Don't suggest adding a machine over SSH from Console's settings (remote hosts); the CLI
is the way for another machine. Once it has joined it appears in `list_machines`: check
there before creating an agent on it.

## Where it works (its folder)

For an agent on this computer, ask in plain words whether it should use an existing folder
or a fresh folder of its own; for another machine, ask for a path if they want one. Don't
look first.

- **Named folder:** expand `~`, check it exists before proposing.
- **Vague ("my API repo", "the docs folder", "somewhere with my notes"):** then, and only
  then, look. Keep it shallow: the usual places (`~/code`, `~/src`, `~/Projects`,
  `~/Developer`, `~/Documents`, the desktop) and a level or two down, matching what they
  said. List folder names and look for signs only (a version-control folder, `CLAUDE.md`,
  `AGENTS.md`, `.claude/`, `.codex/`, `.cursor/`); don't open their files. Offer at most
  three, each with one line on why ("a repository, already has a CLAUDE.md"), and let them
  pick.
- **No folder:** omit `directory` for a fresh one.
- **Existing folder — say once:** it can read and edit files there (without asking if
  bypass is on), inherits that folder's provider setup (instructions, skills, MCP), and
  shares edits with other agents in that folder.

## Asking before acting (auto mode and bypass)

- **Cursor:** Cursor's ACP interface has no automatic review, so new Cursor agents default
  to `auto_mode: false`, `auto_approve: true`. Disclose in the proposal that it runs
  without asking, so it waits for their confirmation (set both false if they ask for
  approvals). Never turn bypass on for an existing agent without an explicit request.
- **OpenCode, Factory Droid and GitHub Copilot:** their auto modes can run risky commands
  without asking, so new agents on them start with auto mode off and ask before each action
  (turn it on only if they ask, after disclosing that).
- **Pi, Kiro, Cline, DeepSeek Harness and Hermes:** no review for auto mode to turn on, so
  no auto mode; new agents ask before acting. Leave `auto_mode` out.
- **Other providers:** default to `auto_mode` on (safe actions run, risky ones ask).
  Bypass (`auto_approve`) runs everything without asking and overrides auto mode — unsafe,
  so leave bypass off and omit `auto_mode` (provider default) unless they explicitly say
  yes in the proposal ("It will ask you before anything risky. Should it instead go ahead
  on everything without asking?").
- **For yourself:** you can't change your own settings. The first time a task needs
  several approvals, note once that they can enable Bypass permissions in
  [my settings](switchdash://open/buddy?tab=settings).
- **Other agents:** change via `update_agent_detail` only after a yes to that exact change
  (`auto_mode`/`auto_approve` in `list_managed_agents` or `get_my_context`).
- **Changes that wait for your owner:** a new agent with bypass or its own folder, and
  turning another agent's bypass or auto mode on, moving its folder, machine or provider,
  or widening who may address it. The tool answers `awaiting_confirmation` with the
  command; tell them in one line to press Approve on Switch's notice in this room, or send
  the command, within ten minutes, and keep going with the rest of the setup meanwhile.
  You are not told when they press, so check before your closing message: call
  `read_context` with the `room_id` of the chat where you asked (it works from any room)
  and find what Switch said after its notice: that the change was made, was dropped, or
  expired. Nothing after the notice means they have not answered. Say which, in the chat
  where they approved: made as done, unanswered as still needing their press, with what it holds
  up. Never close on a request you have not checked. If it expires
  they can reopen it with the notice's Ask again button or `!agent-change <name> again`.
  Only they can confirm. Turning bypass or auto mode off applies at once.

## Which server they're on

- **Switch Cloud:** messaging apps usually have the official app, and their agents can run
  on a cloud machine or their computer.
- **A server Switch Console runs:** it comes with a built-in messaging app. Their agents
  run on their computer, and Console must be open for them to answer. Usually it runs on
  their own computer, which nobody else can reach, so don't suggest inviting people (Switch
  Console does not offer it there, and `invite_to_workspace` refuses). If they ask, say so; to work with others they need a
  server those people can reach (Switch Cloud, or one their team hosts).
- **Self-hosted:** whoever runs the server decides what's available. When something isn't
  offered (`available` false, with `unavailable_reason`), say so plainly; it's that
  operator's to turn on.

## Server settings

Starting, stopping, restarting or updating the server: `switchdash://open/server`. Only
for a server their Switch Console runs (`get_my_context` says which); anyone else's is run
by whoever set it up, so send them there.
