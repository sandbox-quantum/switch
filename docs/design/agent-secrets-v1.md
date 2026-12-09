# Agent secrets, v1

Status: draft for discussion. Nothing here is built. Every new tool, route and
setting below is proposed.

This note proposes how people give their own secrets (API keys, database
passwords) to their agents without pasting them into chat. It reuses two parts
that already work: service connections
([`service-connections-v2.md`](service-connections-v2.md)) and provider logins
sealed to a machine's key
([`agent-controllers-v1.md`](agent-controllers-v1.md)). Terms (machine,
controller, enrollment, session host) are as in those docs.

## Problem and scope

Switch has no general place for a person's own secrets. Today people:

- paste a key into a chat message, where the chat platform and Switch both
  store it;
- or write it into the agent's instructions, where every session reads it.

In scope: a secret no catalog service covers. Examples: a key for your own
API, a key a script needs, a database password.

Out of scope, because they already work:

- **Catalog vendors.** A service connection holds the token, and the session
  host keeps it out of the coding tool.
- **Model-provider logins.** These are sealed to one machine.

## What we reuse

| Part | What it does today | Where |
|---|---|---|
| Service connections | The session host serves each granted vendor MCP server on loopback. It asks for the token per call, adds it to the session's redactions, and calls the vendor with redirects refused. No token is in the coding tool's environment, arguments or files. | [Sessions](service-connections-v2.md#sessions), [Keys](service-connections-v2.md#keys) |
| Sealed provider logins | At enrollment the controller makes an X25519 keypair and gives Core the public half. Console seals the login to it (X25519, HKDF-SHA256, AES-256-GCM, with the controller id and provider in the AAD). Core checks the envelope's shape and key id, and stores ciphertext it cannot open. | `core/switch_core/management/sealed_logins.py`, `console/packages/agent-providers/src/sealed-login.ts` |
| Session redaction | Exact-value scrubbing of the logs, journals and transcripts the host writes. Values are added as they are issued. | `console/packages/agent-providers/src/host/redaction.ts` |
| Environment allowlist | The coding tool gets only the provider variables and a few basics (`PATH`, `HOME`, ...), not the host's whole environment. | `console/packages/agent-providers/src/host/agent-env.ts` |

Service connections also show the cost of a key that never expires: only the
vendor can revoke it, so it is handed out only where
`ALLOW_NON_EXPIRING_KEYS` allows. The same problem applies here, and we
cannot avoid it (see [Revocation](#revocation-what-it-can-stop)).

## Where plaintext can end up

| Place | Today, with a pasted key | With this design |
|---|---|---|
| Chat platform | Stored, under the platform's retention | Never, unless someone types it there |
| Switch database | Stored as a message | Ciphertext only |
| Machine disk | In transcripts and logs | Sealed at rest. Visible mode: the env of the process or a 0600 file |
| Session host | Sees it in the conversation | Holds the value in memory |
| Agent process (coding tool) | Has it | Handle mode: no. Visible mode: yes |
| Model context and the model provider's logs | Yes | Handle mode: no, unless the agent finds it. Visible mode: yes, as soon as it is read |
| Transcripts and room posts | Yes | Best-effort redaction only |

**The rule: anything the agent process can read, the model can read, and the
model can leak.** Redaction does not change this.

## Getting a secret in

A secret never goes through chat. There are two ways in.

1. **The owner adds it in Switch Console.** A form takes a name
   (`EXAMPLE_API_KEY`), the value, a note on what it is for, and the delivery
   mode.
2. **An agent asks for it.** A new Switch tool (proposed):

   ```
   request_secret(name, purpose, delivery)   # delivery: "handle" | "visible"
   ```

   It posts a private request card that only the agent's owner can answer.
   The owner answers it in Switch Console. On a chat platform, the card
   links to Console; the value is never typed into chat. The agent gets back
   a result (`granted`, `declined`, `pending`) and, if granted, the handle or
   the variable name. It never gets the value. The idea comes from the
   request-secret card in T3 Code, an open-source agent app.

In both cases Console seals the value on the owner's device to the target
machine's key. Core stores and relays only ciphertext. A new AAD label
(proposed: `switch-agent-secret-v1\n<controller id>\n<secret id>`) keeps a
sealed secret from opening as a provider login, or as another secret.

```mermaid
sequenceDiagram
  participant A as Agent
  participant C as Core
  participant O as Owner (Console)
  participant M as Machine (controller + session host)
  A->>C: request_secret(name, purpose, delivery)
  C->>O: private card (owner only)
  O->>O: type value, seal to machine key
  O->>C: ciphertext + grant (owner confirms)
  C-->>A: granted: handle or variable name
  M->>C: launch: grant check, fetch ciphertext
  M->>M: open with private key, deliver
```

**A value typed into chat is out of our control.** Switch Trust may redact
it, but the chat platform has stored it. Console should say: rotate the key.

## Who can grant

- **Only the owner, and only to their own agents.** The owner confirms each
  grant, as for a service grant.
- **Agents cannot create, grant or read values through any Switch tool.**
  There is no tool that reads a secret's value. `request_secret` only asks.
- **An agent can list the names of the secrets granted to it** (proposed:
  `list_my_secrets`), with each one's mode. It never sees values.
- **Addressing matters.** An agent that others can address can be asked to
  use a secret for them, as with a service grant (`addressing_open` in
  [Grants](service-connections-v2.md#grants)). Console should warn when a
  secret is granted to such an agent.

## Delivery: two modes

The owner picks one mode per grant.

### Handle (hidden): for Switch's own tools

The agent gets an opaque handle, for example `secret://EXAMPLE_API_KEY`. It
can pass the handle only to Switch tools that take one. Candidates:

- add a custom HTTP MCP server with an auth header (proposed tool);
- a pasted-key service connection.

The session host swaps in the value on the machine, the same way it already
puts vendor tokens into the MCP servers it serves on loopback. Core cannot
do the swap: it holds only ciphertext. The host adds the value to the
session's redactions, and it refuses redirects, as for vendor servers.

A handle must not become a way to send the key anywhere. So in v1 a handle
grant names the one origin the value may go to (`https://api.example.com`).
The host refuses any other.

Honest limits:

- **Same OS user.** The host runs as the same OS user as the agent. A handle
  hides the key from casual reads, not from a determined agent with a shell.
  It can read the host's memory or files.
- **The downstream server gets the value.** That is the point of sending it.
- **Hiding a key does not limit what it can do.** The agent can make the tool
  do anything the key allows. Use a narrowly scoped key.
- **Not a general broker in v1.** Phase 1 covers only a short list of Switch
  tools that take a handle. A broker for arbitrary scripts and HTTP calls is
  phase 2. Its hard parts are which hosts and which operations to allow, and
  redirects.

### Visible (env or file): for scripts and commands

The machine sets the secret as an environment variable for that agent's
sessions, or writes it to a 0600 file. Scripts and commands can then use it.

- **The model can read it and leak it.** Console says so when the owner picks
  this mode.
- **An environment variable applies to new sessions.** A process's
  environment cannot change after launch, so a secret granted mid-session
  reaches a running session only as a file.
- **Reserved names.** A secret cannot overwrite a name Switch or the coding
  tool depends on. Reserved:
  - every `SWITCH_*` name (the runtime's `SWITCH_API_TOKEN`,
    `SWITCH_API_ENDPOINT`, `SWITCH_AGENT_ID`, and others);
  - every name in `EXECUTION_INHERIT_ENV` in `agent-env.ts` (provider
    variables such as `ANTHROPIC_API_KEY`, proxies, `PATH`, `HOME`);
  - names that load code, such as `NODE_OPTIONS`, `LD_PRELOAD` and
    `DYLD_*`.

## Local and remote machines

A secret is sealed to the target machine's enrolled key, with the same
mechanism as provider logins. The same rules hold for Console's own machine
and for a remote one.

Trust assumptions:

- **The machine's key enrollment is trusted.** Core registers a key once. A
  different key is refused, and the machine must enroll again.
- **Console and the owner's device are trusted when sealing.** Malware there
  sees the value as it is typed.
- **Core cannot read values, but it could swap a machine's key.** Today
  Console reduces this risk. It uses the key it read from the machine, or the key
  it pinned the first time (trust on first use). It asks the owner to check
  a changed key by fingerprint, which the controller prints too. A first
  use on a remote machine is only as good as that fingerprint check. Sealing
  in a browser runs code Core serves, so v1 should seal in Console only.
- **On a cloud machine, whoever runs the machine can read its secrets.**
- **Agents that share one OS account can read each other's secrets.**
  Per-agent grants control delivery, not isolation. A controller that runs
  each agent as its own Linux user (`--agent-runtime separate-user`) gives
  real separation between agents.

## Revocation: what it can stop

| Case | What happens |
|---|---|
| New sessions | Refused. The host checks the grant with Core at launch, and fails closed when Core cannot be reached. |
| Running sessions | Proposed target: end the session. It already had the value; child processes or copies may remain. |
| Requests already started | They finish. |
| Offline machine | No promise until it reconnects. It cannot start a new session with the secret, because the launch check fails closed. |
| The key itself | Only rotating it at the vendor ends it. |

So prefer short-lived, narrowly scoped keys. We give targets, not a fixed
number of seconds. Service grants re-check at most every 30 seconds, and a
similar target fits here.

## Audit and redaction

- **Log each delivery:** who, which secret name, which session, when. Never
  the value.
- **The log shows who received a secret, not which calls used it.**
- **Redaction is best effort.** Reuse the session's redactions: add each
  value as it is delivered. A model can encode or transform a value
  (base64, reversed, split), and exact-value matching misses that.
- **Room posts need a new step.** The session's redactions cover what the
  host writes. An agent's room posts go to Core through the Switch tools, and
  only Switch Trust checks those today. Scrubbing granted values from posts
  is proposed.

## Comparison with T3 Code

As we read T3 Code's public source:

| | T3 Code | Switch (proposed) |
|---|---|---|
| Storage | Plaintext 0600 files, or a 1Password reference | Sealed to the machine. Core holds ciphertext |
| Intake | Private request card | Private request card, answered in Console |
| Hidden path | One-use reference, used by T3's server tools | Handle, swapped in by the session host |
| Visible path | A file that lasts 24 hours, plus env from settings | Env or file, per grant |
| Output scrubbing | None. Relies on model behaviour and evals | Best-effort redaction |

## Phases

**v1**

- Console form and the `request_secret` card.
- Sealing to the machine's key.
- Per-agent grants, confirmed by the owner.
- Online grant check at launch, failing closed.
- Visible delivery (env or file), with reserved names.
- Handles for a short list of Switch tools, each bound to one origin.
- Delivery log.
- Best-effort redaction, in transcripts and room posts.

**Phase 2**

- A general broker for scripts and HTTP (allowed hosts and operations,
  redirects).
- Secrets shared across a workspace.
- Rotation reminders.

## Open questions

1. **Workspace-shared secrets.** Should an admin be able to share a secret
   with a team's agents? Who confirms, and whose machine key seals it?
2. **Visible mode in v1.** Do we offer it at all, given that the model reads
   it?
3. **Cloud machines.** Who holds the key, and what can the operator read?
4. **Handle lifetime.** One use, or the whole session?
5. **First tools.** Which Switch tools take a handle first?
6. **Keys that never expire.** Do we warn, or refuse unless a setting like
   `ALLOW_NON_EXPIRING_KEYS` allows them?
