# Switch templates: the language

A template is one YAML document that says what to create: an agent, a room,
or several of each, with the values the deployer may change declared up
front. Switch Console reads it on the Templates page, builds one form from
its `params:` block, and creates everything in one pass. Nothing the form
fills in comes from anywhere but the document: every default, every choice
of what to ask and what to fold away, and every fallback order is written in
the template.

This page is the reference. `switch-expert/template.yaml` at the repository
root is the worked example, and `examples/` holds more.

## Contents

1. [A first template](#a-first-template)
2. [Document structure](#document-structure)
3. [Params](#params)
4. [Placeholders and builtins](#placeholders-and-builtins)
5. [The agent block](#the-agent-block)
6. [The room block](#the-room-block)
7. [Groups](#groups)
8. [Kickoff](#kickoff)
9. [Where an agent works](#where-an-agent-works)
10. [The form block](#the-form-block)
11. [Version 2](#version-2)
12. [Agents and saved templates](#agents-and-saved-templates)
13. [Installs and updates](#installs-and-updates)
14. [Validation](#validation)
15. [Versioning](#versioning)

## A first template

```yaml
version: 1
params:
  name:
    type: string
    label: Agent name
    default: jq expert
  bridge:
    type: bridge
    default: [$first]
  provider:
    type: provider
    default: [claude, codex, opencode]
    input: advanced
  location:
    type: location
    default: local
    input: advanced
  directory:
    type: directory
    default: "{$agents_dir}/{agent}"
    input: advanced
agent:
  display_name: "{name}"
  provider: "{provider}"
  location: "{location}"
  directory: "{directory}"
  repo: https://github.com/jqlang/jq
  addressing: anyone
  instructions: |
    You help people write and debug jq filters. Read the jq source in
    `jq/` inside your directory rather than answering from memory.
room:
  name: "Ask {agent}"
  bridge: "{bridge}"
  agents: ["{agent}"]
  users: ["{$creator}"]
kickoff: "@{agent} hi, introduce yourself in two lines."
```

The form for this template shows two inputs, the agent's name and the
messaging app, both filled in, and an Advanced fold with the provider, the
machine and the directory. One click creates the agent, then the room with
the agent and the deployer in it, then posts the kickoff.

Every agent a template creates must say what runs it, where, and in which
folder; the Console has no defaults of its own for them. See
[The agent block](#the-agent-block).

## Document structure

A document has these top-level keys. All are optional except that it must
describe at least one thing to create.

| Key | What it is | Created by |
|---|---|---|
| `version` | The format version, an integer. `1` today. | |
| `params` | The inputs of the form, each with a type and a policy. | |
| `agent` | One agent to create. | The server (a managed agent), or Switch Console |
| `agents` | A list of agents to create. | The server (managed agents), or Switch Console |
| `room` | One room to create. | The server |
| `group`, `rooms`, `links` | A room group, its rooms, and links between them. | The server |
| `kickoff` | A message posted into the room once it exists. | The server |
| `form` | How the form folds things away. | Switch Console |

There is only one kind of template. A listing shows a document as an agent,
room or group template by looking at which keys it has, so a saved document
with `agents:` and `room:` is listed as a group. Nothing about the language
changes with the kind.

Two engines read the document. Switch Console draws the form and resolves
the params only it can answer (a `location` on this computer or an SSH
host). The server creates the agents, as managed agents on the deployer's
machines, then the rooms, and resolves the params that name things it has
(machines, messaging apps, agents, rooms, users). On a server without agent
management the Console creates the agents itself and the server only the
rooms, through `POST /rooms/from-yaml`. Both read the same document under
the same rules.

## Params

### Configuration model

```yaml
params:
  <name>:
    type:         string | number | boolean | enum | agent | bridge | room | user
                  | provider | location | directory
    description:  text
    label:        text
    default:      value, or a list of candidates
    required:     true | false
    input:        ask | advanced | fixed
    enum:         [choices]          # enum only
    multiline:    true | false       # string only
    pattern:      regular expression # string only
    min:          number             # number only
    max:          number             # number only
```

A param is referred to as `{name}` anywhere else in the document. The key
is the name; keep it a plain identifier.

### Specification

**`type`**. Data type: one of the names below. Default: `string`.

| Type | Value | Who resolves it |
|---|---|---|
| `string` | Text. | |
| `number` | An integer or decimal. | |
| `boolean` | `true` or `false`. | |
| `enum` | One of the strings in `enum:`. | |
| `agent` | The name of an agent the server has. | The server checks it exists. |
| `bridge` | The display name of a messaging app set up on the server, or `Switch Console`. | The server checks it exists. |
| `room` | The name of a room on the server. | The server checks it exists. |
| `user` | A username on the room's messaging app. | The server looks it up on the app. |
| `provider` | A coding agent id: `claude`, `codex`, `opencode`, `antigravity`, `cursor`, `deepseek-harness`, `pi` or `mistral-vibe`. | Read when the agents are created; never in the room document. |
| `location` | Where an agent runs: `local`, or an SSH host name the Console knows. | Switch Console; never in the room document. |
| `machine` | One of the deployer's machines on the server, by name or id. | Read when the agents are created; never in the room document. |
| `directory` | An agent's working directory, on the machine it runs on. | Read when the agents are created; never in the room document. |

**`description`**. Data type: text. Shown under the input.

**`label`**. Data type: text. The name of the input on the form, when the
key is not a good one ("Agent name" for `name`). Without it the form shows
the key, or a stock label for `bridge`, `provider`, `location`, `directory`
and `room`.

**`default`**. Data type: a value of the param's type, or for `agent`,
`bridge`, `room`, `provider` and `location` a list of candidates. Default:
none. A single value fills the input before the deployer touches it. A list
is a fallback chain, tried in order: the first candidate the server (or,
for `provider` and `location`, the Console) has wins. Two words are
special inside a chain:

- `$first`: the first thing of that type. For a bridge, the server's default
  messaging app; for an agent or a room, the first by name; for a provider,
  the first coding agent installed where the agent runs; for a location,
  this computer.
- `$new`: for a `room` param only, the room this document's own `room:`
  block describes. See [Where an agent works](#where-an-agent-works).

```yaml
bridge:
  type: bridge
  default: [Slack, Mattermost, $first]   # Slack if set up, else Mattermost, else the default app
```

**Switch Console.** A room whose `bridge` is `Switch Console` is on no
messaging app. The person who runs the template is in it, so it shows up in
their Switch Console chats; when an agent runs the template, that's the
agent's owner. It names no `users`. A `bridge` param offers it after the
messaging apps, and `$first` never picks it, so a template gets it only by
naming it, as a value or in a chain (`default: [Switch Console, $first]`).

A chain with no hit leaves the input empty. With `required: true` that
blocks creation, and the message names the candidates that were tried.

**`required`**. Data type: boolean. Default: `true` when there is no default
or the default is a chain, `false` when there is a single default value.
Whether the value may be empty when the template is used. Only a `string`,
a `bridge` or a `room` param may be optional without a default: an empty
string is substituted, a room whose `bridge:` reads an empty bridge param
is created on the server's default messaging app, and an empty room param
drops out of the list it was written in, which for an agent's `join` means
no room. Every other type needs a default to be optional.

**`input`**. Data type: `ask`, `advanced` or `fixed`. Default: `ask`. How the
form shows the param.

- `ask`: a visible input, filled from the default when there is one.
- `advanced`: filled from the default and folded away, one line with a
  Change button. The deployer who accepts the value never sees the control.
  Without a default, or when the value is empty or wrong, it opens by itself.
- `fixed`: shown, not editable. The value is the default. This exists so
  an author can name and describe a value instead of burying a literal in
  the document, and loosen it later by changing one word. Needs a default.

**`enum`**. Data type: list of strings. The choices of an `enum` param. The
default, when given, must be one of them.

**`multiline`**. Data type: boolean. Default: `false`. A `string` param
carrying long text (a brief, instructions) renders as a text area, which
keeps pasted newlines.

**`pattern`**. Data type: a regular expression. A `string` param's whole
value must match it. Checked on the form as the deployer types and again
by the server.

**`min`**, **`max`**. Data type: number. Inclusive bounds of a `number`
param. Checked on the form and by the server.

### What the form does with a param

The form lists the params in the order the document declares them, so the
author decides the order. The `ask` params come first; the `advanced` and
`fixed` ones sit together in one fold below them (see
[The form block](#the-form-block)), in the same order. A param that only the
room part reads is left out while the room is not being created, since it
does nothing then.

Beside the inputs, a preview shows a card for every agent and room the
template creates. An agent's card shows the provider, machine and directory
it will get, as the inputs resolve them.

A `provider`, `location` or `directory` param that no agent's field reads
applies to every agent.

The Create button stays disabled while a required param is empty, a value
breaks its `pattern` or bounds, or an agent is missing its provider,
location or directory, and says which.

## Placeholders and builtins

Any string in the document may contain `{name}` for a declared param. When
a whole field is one placeholder the typed value is substituted (so a
boolean param can fill a boolean field); inside longer text the value is
written as text. A `{word}` that names no param is left as written.

Some placeholders are filled in without being declared:

| Placeholder | Value | Filled by |
|---|---|---|
| `{$creator}` | The deployer, as the room's messaging app knows them: the account they linked there. On a room with no messaging app, their gateway name. | The server |
| `{$creator_email}` | The deployer's email. | The server |
| `{$date}` | Today's date, `YYYY-MM-DD`. | The server |
| `{$timestamp}` | The current Unix time. | The server |
| `{$agents_dir}` | The directory the Console keeps agents under, on the machine the agent runs on. | Switch Console |
| `{agent}` | In a document with a single `agent:`, that agent's identifier. | Switch Console |

A template that puts `{$creator}` in a bridged room needs the deployer to
have linked their account on that messaging app; the form says so and
offers to link it.

## The agent block

```yaml
agent:
  name:           identifier
  display_name:   text
  icon_url:       https URL
  description:    text
  instructions:   text
  provider:       claude | codex | opencode | antigravity | cursor | deepseek-harness | pi | mistral-vibe | "{param}"
  machine:        machine name or id | "{param}"
  location:       local | ssh host | "{param}"
  directory:      path | "{param}"
  model:          text | "{param}"
  advanced_config: { key: value }
  isolation:      shared | isolated
  auto_mode:      true | false
  auto_approve:   true | false
  can_manage_agents: true | false
  connections:    [ service, or {service, access, repos} ]
  repo:           URL
  sources:        [ {label, url} or url ]
  addressing:     owner | owner-agents | anyone
  join:           [ room name or "{param}" ]
  allow_existing: true | false
```

`agents:` is a list of the same block, for a template that creates a team.
In that form a room refers to each agent by the text written as its `name`
(`"{team}-triager"`).

**How agents are created.** On a server with agent management, every agent
a template creates is a *managed agent* of the deployer: Switch registers it
and places it on one of the deployer's machines, whose controller runs it.
The whole run goes to the server in one request (`POST /gateway/rooms/from-template`
from Switch Console, `run_template` from an agent), and the server checks it
whole before creating anything: each machine is the deployer's, online, with
the provider installed and signed in; each name is free; each connection is
the deployer's to grant; the room half is valid; and, when an agent runs
the template, its kickoff reaches the agents it mentions. A run that cannot
be done is refused with every problem and its reason code (such as
`controller_offline`, `provider_not_installed`, `provider_login_missing`,
`name_taken`, `connector_not_connected`), and nothing is created. When the
rooms then fail, the agents the run created are deleted again. An agent
running a template needs its owner's "can manage agents" capability. On a
server without agent management, Switch Console creates the agents itself,
on this computer or an SSH host, as before.

An entry with `allow_existing: true` lets the deployer fill it with an
agent the server already has instead of creating it: its card on the form
offers New agent or Existing agent. Without it the agent is always created,
and the form offers no such choice.

```yaml
agents:
  - name: "{team}-reviewer"
    allow_existing: true
    instructions: Review what the fixer opens.
```

**`provider`**, where it runs (**`machine`** or **`location`**) and
**`directory`** are required for every agent the template creates: each
written on the entry, literally or as a `{param}`, or through a param of
that type that no entry's field reads, which then applies to every agent.
Nothing fills in what the document does not say. A document missing one is
still saved, with a warning; the run refuses to create from it and names
what is missing.

**`name`**. The identifier the agent is created under and addressed by:
lowercase letters, digits, `.`, `-` and `_`, starting with a letter or
digit. When omitted, the Console derives it from `display_name` the same
way it derives an identifier from a name typed in its own dialog. A name
that an agent on the server already has blocks creation with a message;
nothing is renamed behind the deployer's back.

**`display_name`**. How the agent is shown to people. Write it as `{param}`
to let the deployer change it.

**`description`**. What the agent is for, shown to others.

**`instructions`**. The agent's brief. Required. The Switch expert's source
in `switch-expert/` keeps it in `AGENT.md` next to the template; the server
writes it in when it serves the template.

**`provider`**. The coding agent that runs it. A literal fixes it; `{param}`
of type `provider` lets the template say how much choice the deployer has.

**`machine`**. Where it runs, as one of the deployer's machines on the
server: its name or its id. A `machine` param offers the deployer a choice
among their machines; `default: [$first]` is the first online machine that
can run the agents' providers.

**`location`**. Where it runs, as Switch Console knows it: `local` is this
computer, otherwise an SSH host the Console knows. That is the Console's
idea, not the server's: on a server with agent management a location names
a machine only when it is the name or id of one of the deployer's machines
there, and otherwise the first online machine that can run the agent stands
in, as `$first` would. The form shows a `location` param as a choice among
the deployer's machines there. Without agent management, the Console runs
the agent on this computer or the SSH host, as before.

**`directory`**. Its working directory on that machine. `{$agents_dir}` and
`{agent}` are useful here: `"{$agents_dir}/{agent}"` gives the agent a
folder of its own under the one its machine keeps agents in, which the
machine creates.

**`model`**. The model the provider runs. Absent, the provider's default.

**`advanced_config`**. The provider's advanced settings, keyed as Switch
Console's "Advanced configuration" (and `get_advanced_config`) lists them,
such as `{effort: high}`. Each value is checked against the provider's
setting.

**`isolation`**. `shared` (the default) runs the agent inside its machine's
controller; `isolated` runs it as a process of its own.

**`auto_mode`**. Auto mode: the provider's own automatic review decides
which actions need approval, so safe ones run without asking and risky ones
still ask a person. Default `true`, except for `opencode`: OpenCode's auto
mode has no review and runs every command without asking, so an OpenCode
agent defaults to `false` and asks before each action. Set `true` for one only
when that is what its owner wants.

**`auto_approve`**. Bypass: the agent runs every tool without any permission
check. It overrides `auto_mode`, and is unsafe. Default `false`.

**`icon_url`**. The agent's picture: an absolute `https://` URL, checked as
an icon set on the agent's page is. Without one it gets the picture drawn
from its name.

**`can_manage_agents`**. Turns on the agent's "can manage agents"
capability: it may list the deployer's machines and create managed agents
on them, acting for the deployer. Default `false`. The deployer owns every
agent the template creates, so the capability is theirs to give; an agent
deploying a template already has it, or it could not create agents at all.
Only on a server with agent management.

**`connections`**. The deployer's own connections (GitHub, Atlassian, and
the rest of Connectors) granted to the agent once it exists.
Each entry is a service name, or `{service, access, repos}`: `access` is
`read` (the default) or `write`, and `repos` lists the GitHub repositories,
as `owner/name`, a GitHub grant reaches; they must all be reachable through
one installation of the GitHub App. The deployer must have connected each
service, with write access to grant write, and connections must be on for
the server. The form shows each connection on the agent's card, and whether
the deployer has it.

**`repo`**. A repository the agent works from. A managed agent's
instructions tell it to clone the repository into its directory; it grants
nothing, so a private repository needs a `github` connection listing it, or
credentials on the machine. On a server without agent management, the
Console clones it (shallow) into the directory before the agent first runs;
if that fails the agent is still created and clones it itself.

**`sources`**. Pages the agent should read. Shown to the deployer; the agent
fetches them itself.

**`addressing`**. Who may talk to the agent: `owner` (the default), the
deployer only; `owner-agents`, the deployer and their other agents;
`anyone`, every member of its rooms. Set right after the agent is created.

**`join`**. Rooms the agent is added to once it exists, by name or through
a `room` param. See the next section but one. Switch Console adds it after
the run; `run_template` refuses a `join`.

**`allow_existing`**. Data type: boolean. Default: `false`. Whether the
deployer may use an agent the server already has for this entry instead of
creating it.

## The room block

```yaml
room:
  name:            text
  description:     text
  instructions:    text
  bridge:          messaging app display name, or "{param}"
  channel_type:    channel_public | channel_private
  read_visibility: public | ...
  write_visibility: public | ...
  agents:          [ agent names ]
  users:           [ usernames ]
  roles:           [ ... ]
  references:      [ ... ]
  packages:        [ {id: package id} or {name: package name} ]
  docs:            [ ... ]
  aliases:         { agent name: alias }
```

The same shape `POST /rooms/from-yaml` accepts and `GET /rooms/{id}/yaml`
exports, so an exported room is a valid template once you add `params:`.
`examples/room-templates/red-blue-workroom.template.yaml` documents every
field in place.

`roles:` are hats the room's agents can assume, each
`{name, instructions, exclusive}`; an `exclusive: true` role (the default is
`false`) has one holder at a time. `references:` attach outside material:
`{id: ...}` or `{name: ...}` attaches a reference that exists, and one that
is missing, ambiguous or not the deployer's to read stops the run; an entry
with `type`, `name`, `description`, `instructions` and `value: {urls: [...]}`
creates a new one (private unless `read_visibility` / `write_visibility` say
otherwise). `docs:` are documents created in the room, each
`{name, description, instructions, content}`; an agent in the room whose
owner can edit the room may update or delete them, as for its roles. An
exported room writes roles
and docs in full and references by `id`.

`agents:` names agents that exist on the server, plus the ones this
document creates by the text written as their `name`. `users:` names people
by their username on the room's messaging app; `{$creator}` puts the
deployer in. Without `bridge:` the room is created on the server's default
messaging app; on a server with none, it is a Switch-only room.

`packages:` attaches packages that already exist, by `id` or by `name`; a
template never creates or changes one. The deployer must be able to read
each package, as when attaching it by hand, and a name must match exactly
one package they own or that is public. A package that is missing, ambiguous
or not theirs to attach stops the run before the room is created. An
exported room lists its packages by `id`.

## Groups

```yaml
group:
  name: text
  description: text
  color: text
rooms:
  - <room block>
    kickoff: text
links:
  - { from: room name, to: room name, label: text }
```

`group:` with `rooms:` replaces `room:` for several rooms. Each room may
carry its own `kickoff:`; a top-level `kickoff:` on a group document is an
error, since it would not say which room it belongs to. `links:` are
optional and connect rooms of the group by name.

## Kickoff

```yaml
kickoff: |
  @{agent} hi. Introduce yourself in two lines.
```

Posted into the room on behalf of the deployer once the room exists and
its members have joined. An agent starts working when a message addresses
it, so mention the agent here or it sits in the room without answering.
Needs a `room:`; on a group document it goes inside each room entry.

**When an agent runs the template.** The kickoff speaks for that agent, not
its owner, so the agents it mentions wake only if their addressing admits
it. The server checks this before creating anything: if a mentioned agent
would ignore the kickoff, nothing is created and the agent is told which
one and why. The kickoff also carries the run so far, the rooms that led to
this one and who made them, so the agents it wakes can see what already
happened.

**Runs.** Every room an agent creates is recorded in a run: the room it was
working in, and the room the run started from. A template a person runs is
a run of its own; an agent creating a room from an ordinary room, such as a
lobby, starts a new run with that room. Runs are listed in Switch Console
under Templates, Recently used, as a tree, and the owner of an agent in the
run, the person who ran its template, or an admin can stop one. A stopped
run keeps its rooms; agents just cannot create more in it. An agent creates
one room at a time, and when it asks for a room with the same kickoff as one
it already made further up the same path, the run is paused. Continuing it
wakes that agent where it stopped, so the run carries on.

## Where an agent works

Three shapes cover the cases, each one line of template.

**The described room, no choice.** A `room:` block with no `room` param.
The room is always created with the agent in it.

```yaml
room: { name: "Ask {agent}", agents: ["{agent}"] }
```

**A room the deployer picks.** A `room` param the agent `join`s.

```yaml
params:
  where: { type: room, label: Room }
agent:
  join: ["{where}"]
```

**A choice, with the described room as the default.** Both, with `$new`
in the param's chain. The form offers the template's room as "New room"
alongside the rooms that exist.

```yaml
params:
  where: { type: room, default: [$new] }
agent:
  join: ["{where}"]
room: { name: "Ask {agent}", agents: ["{agent}"] }
```

When a `join` param exists, the template's room is created only when the
param resolves to `$new`. A document with neither `room:` nor `join:`
creates the agent and stops.

On the form, a `room` param an agent joins is a switch with the param's
label, in its declared place, on when its chain resolved to a room and off
otherwise. The room choice sits under the switch, only while it is on. The
room's own params (its messaging app, its members) are shown only while the
template's room is the one being created. With `required: false` and no
default the switch starts off, and turning it on offers the template's
room first; the Switch expert ships that way. With `default: [$new]` it
starts on.

```yaml
params:
  where:
    type: room
    label: Start it in a room
    required: false
```

## The form block

```yaml
form:
  advanced:
    label: Advanced
    open: false
```

Every `input: advanced` and `input: fixed` param sits in one fold below
the asked inputs, in declaration order. `label` names the fold; `open` says
whether it starts open. Folded, it shows its values on one line with a Change
button, and it opens by itself when something inside it is empty or wrong.
The block is the Console's; the server ignores it.

## Version 2

`version: 2` writes a template as resources, each with a key and a type,
instead of blocks whose meaning comes from where they sit. Version 1
documents keep working unchanged. A version 2 template creates managed
agents, so it needs a server that runs agent management.
The Switch expert, `switch-expert/template.yaml`, is a complete one;
`examples/agent-templates/switch-expert.v2.template.yaml` is the same with its
instructions inline, to paste into the Use page.

```yaml
version: 2
params:
  start_in: { type: enum, enum: [nowhere, new_room, existing_room], default: nowhere }
  existing_room: { type: room, if: "{start_in} == existing_room" }
  machine: { type: machine, default: [$first], input: advanced }
resources:
  expert:
    type: agent
    display_name: Switch expert
    instructions: Answer questions about Switch.
    provider: claude
    machine: "{machine}"
    directory: "{$agents_dir}/{expert.name}"
    join: ["{existing_room}"]
    addressing:
      - if: "{start_in} == new_room"
        value: { anyone_in: [expert_room] }
      - value: anyone
  expert_room:
    type: room
    if: "{start_in} == new_room"
    name: "Ask {expert.name}"
    agents: [expert]
    kickoff: "@{expert.name} hi."
```

**Resources.** `resources:` maps each key (letters, digits, `_`) to a
resource with a `type`: `agent` (the fields of [The agent block](#the-agent-block)),
`room` (the fields of [The room block](#the-room-block), plus its own
`kickoff:` and, inside a group, `group: <key>`), or `group` (`name`,
`description`, `color`, and `links: [{from: room key, to: room key, label}]`).
Several rooms go in one group.

**References.** A resource names another by its key: a room's `agents:` and
`aliases:` take agent keys (or names of agents that already exist), and
`{key.name}` anywhere is the name that resource is created under: an agent's
`name`, or the identifier derived from its `display_name`. A reference to a
resource whose `if:` does not hold is refused.

**`if:`.** The one conditional, and its only forms are `"{param}"` (true when
the value is) and `"{param} == value"` / `"{param} != value"`:

- On a resource: it is created only while the condition holds.
- On a param: it is asked only while the condition holds. A param that is not
  asked reads as empty, and drops out of the lists it was written in.
- In a field's value, written as a list of `{if, value}`: the first whose
  condition holds is taken; an entry with no `if` always holds.

The form asks a param while its `if:` holds and while something that is made
reads it, so the messaging app is not asked when the room it is for is off.

**Addressing.** Besides `owner`, `owner-agents` and `anyone`, an agent's
`addressing` may be `{anyone_in: [room keys]}`: its owner, and anyone in
those rooms of the run, set once the rooms exist.

**`join`.** Rooms that already exist, by name, the agent is added to once it
is created. The server checks each exists and that the deployer may add
agents to it, before creating anything.

**Running.** The server works the run out from the document and the inputs:
which resources the conditions make, each agent's machine and provider, and
the rest as for any template. Switch Console sends the document whole
(`POST /gateway/rooms/from-template-document`), and `run_template` takes it
as any saved template; `agents: {resource key: existing agent}` fills a slot
whose agent says `allow_existing: true`.

## Agents and saved templates

Every template lives on the server. Besides the ones people and agents save
on a workspace, the server serves the official templates that come with
Switch, under `official:` ids (`official:switch-buddy`), first in every
listing, to people and agents alike. Their source is in the repository
(`core/switch_core/official_templates/`). The Switch expert in
`switch-expert/` is no longer served, since switch-buddy supersedes it;
Switch Console still serves it to older servers.
Nobody can change or delete an official template: save a copy under another
name to change it.

Agents can use the templates saved on a workspace through their Switch
tools: `list_templates`, `get_template`, `run_template`, `save_template`,
`update_template` and `delete_template`. `get_template_guide` gives an agent
a condensed version of this document and the schema the server checks
documents against (`core/switch_core/template_guide.py`; keep it in step).

- **What an agent sees.** Every shared template, and its owner's private
  ones. An owner's admin rights do not carry over to their agents.
- **Running.** A room or group template runs the way it does from the
  Console, through the same checks as an agent's own rooms (see
  [Kickoff](#kickoff)). An agent or team template creates its agents as
  managed agents of the agent's owner, on the machines the entries name,
  then the rooms (see [The agent block](#the-agent-block)); the agent needs
  its owner's "can manage agents" capability. `get_template` lists each
  slot with its machine, provider, model, connections and whether an
  existing agent may stand in; `run_template` takes
  `agents: {slot: existing agent}` for the slots that allow one.
- **Saving.** An agent saves for its owner, `private` or `shared` (everyone
  reads it, only the saver changes it), and the template records which
  agent saved it. A name the owner already uses is refused. A document with
  warnings, an agent with no provider for example, is refused and the
  warnings listed, so the agent can fix them or advise whoever asked;
  `bypass_warnings: true` saves it anyway and returns the warnings.
  `update_template` does the same for a new document.
- **Changing and deleting.** Only the agent that saved a template may change
  or delete it; not its owner's templates, and not another agent's.
- **Limiting an agent to templates.** An owner can narrow an agent's "can
  manage agents" capability to chosen saved templates
  (`PUT /gateway/agents/{id}/manage-agents-templates` with
  `{"templates": [ids]}`, or `null` to lift it). The agent then creates
  agents only by running one of those: `create_agent`, a document it writes
  with new agents, and changing a managed agent's definition or machine are
  refused (`templates_only`). Each chosen template must be saved by a person
  or official, since an agent could rewrite one an agent saved. The params a
  chosen template declares are still the agent's to fill, so declare only
  the ones it may choose.
- **Caps.** A server can cap how many agents agents create for one owner
  (`AGENT_CREATED_AGENTS_MAX`, `AGENT_CREATED_AGENTS_PER_DAY`). A run counts
  all its agents at once and creates none when they do not fit
  (`quota_exceeded`). An agent deletes the agents it created with
  `delete_agent`, and only those.

A refusal tells the agent why. The server logs it, naming the agent, and
counts it in telemetry by operation and reason.

## Installs and updates

A template's **revision** is its own edit count, not the language version
(`version: 2`): a saved template's goes up each time its document is
replaced, and an official template's is the last entry in its
`revisions.json`, beside its files. Revisions are recorded when Switch is
released, with the other versions (`just record-template-revisions`, see
RELEASING.md), not by whoever changes a template: between releases a changed
template is served under its last revision, and the release workflow refuses
a release tag while a change is unrecorded.

When the server runs a template whose source it can vouch for, it records
the run as an **install**: the template's id and revision, the inputs it was
rendered with, and, for each agent it created, the template's key for it (a
version 2 resource key) and a fingerprint of each value the template set on
it: instructions, description, icon and display name. It vouches for an
agent's `run_template`, which names the template by id, and for a document
the Console sends with a `template_id`, when the document is exactly that
template's. A document that is an official template's word for word is
recognised without one. A document someone wrote or changed has no install.
The managed agent API returns the install as `template` (`{id, key,
revision}`, or null).

When the server starts, every install of an official template at an older
revision is brought up to the current one:

- A value whose fingerprint still matches (nobody changed it) takes the new
  revision's value. A running agent is told its instructions changed.
- A value somebody changed is left as it is.
- Who may address the agent and whether it can manage agents never change,
  whichever way the new revision would move them.

When anything was left, the agent is told before each message, until it
calls `get_template_status`, which lists what differs from the current
revision and what the template recommends. switch-buddy's instructions have
it explain that to its owner, who decides and makes any change. Every write
is conditional on what was read, so servers starting together update each
agent once. switch-buddies created before installs were recorded are
recorded first, when named as buddies are and still carrying a released
revision's icon or description, as the revision they match most. Saved
templates are recorded but not updated yet.

## Validation

The server checks a document on upload and before provisioning, and the
Console runs the same check as the deployer types. Three findings refuse a
document outright: not YAML, empty, or not a mapping. Everything else is a
warning or an error the deployer sees against the field: an unknown param
type, a default that is not one of the enum's choices, a `$new` in a
document with no room, a placeholder no param declares, a param nothing
uses, an agent whose provider, location or directory the document never
says.

Completeness is warned about on save and enforced on run. A registry keeps
documents written for other versions of the format, so the registry never
refuses one for what it leaves out; the form, which knows exactly what this
Console needs, refuses to create from it and names what is missing. An
agent saving through its Switch tools is stopped at the warnings first and
saves past them with `bypass_warnings`, so it knows before it stores a
template nobody can use yet.

A param field this server does not know is a warning, not an error, since a
registry holds documents written for newer versions of Switch than the one
reading them.

## Versioning

`version: 1` names the format described above; a document without a version
is read the same way. `version: 2` (or a document with `resources:`) is read
as described in [Version 2](#version-2).
