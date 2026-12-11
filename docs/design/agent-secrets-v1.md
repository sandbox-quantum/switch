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
| Chat platform | Stored, under the platform's retention | Not on intake. It still gets there if someone types it, or the agent posts it |
| Switch database | Stored as a message | The secret store holds ciphertext only. Messages can still carry a value an agent leaked |
| Machine disk | In transcripts and logs | Sealed at rest. Visible mode: the env of the process or a 0600 file |
| Session host | Sees it in the conversation | Holds the value in memory |
| Agent process (coding tool) | Has it | Hidden mode: no. Visible mode: yes |
| Model context and the model provider's logs | Yes | Hidden mode: no, unless the agent finds it. Visible mode: yes, as soon as it is read |
| Transcripts and room posts | Yes | Best-effort redaction only |

**The rule: anything the agent process can read, the model can read, and the
model can leak.** Redaction does not change this.

## Getting a secret in

A secret never goes through a chat message. There are two ways in.

1. **The owner adds it in Switch Console.** A form takes a name
   (`EXAMPLE_API_KEY`), the value, a note on what it is for, and the delivery
   mode.
2. **An agent asks for it.** A new Switch tool (proposed):

   ```
   request_secret(name, purpose, delivery)   # delivery: "hidden" | "visible"
   ```

   The room sees only that the agent asked its owner for a secret, with no
   name and no purpose. Only the owner can answer. The details and the
   answer are in Switch Console, or in a native modal on a chat platform
   that has one (Slack, Discord). The value is never typed into a chat
   message. The agent gets back
   a result (`granted`, `declined`, `pending`) and, if granted, the name of
   the tool (hidden) or of the variable (visible). It never gets the value. The idea comes from the
   request-secret card in T3 Code, an open-source agent app.

In Console, the value is sealed on the owner's device to the target
machine's key. Core stores and relays only ciphertext.

**The modal is weaker, by choice.** A value typed into a chat platform's
modal passes through that platform and through Core before it is sealed.
Core seals it at once to the machine's enrolled key, and never stores or
logs the plaintext. The owner's fingerprint check does not apply on this
path. The modal says so and offers Console as the stronger choice.

The AAD binds the grant's scope to the ciphertext: a new label, then the
controller id, agent id, secret id, variable name, delivery mode, the
stored secret's expiry and the session limit, and for hidden mode the
server's full URL and the header template. So a sealed secret cannot open as a provider login, as
another secret, or for another agent or destination.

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
  C-->>A: granted: tool or variable name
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

### Hidden: a custom MCP server the machine serves

In v1 the hidden mode has one consumer: a custom MCP server that the owner
sets up with the grant. The agent never holds the value or a handle to it.
It only sees the server's tools.

The owner gives, in Console:

- the server's URL, which fixes the one allowed HTTPS origin
  (`https://mcp.example.com/mcp` allows only `https://mcp.example.com`);
- the header that carries the secret, with the secret as a placeholder
  (`Authorization: Bearer {EXAMPLE_API_KEY}`).

Core stores the URL and the header template as plain settings, and the value
as ciphertext. The full URL and the template are also sealed into the AAD.
Before it serves the server, the host checks that the settings Core sends
match the AAD, and refuses on any mismatch. So Core cannot point the machine
at another destination. A change to the agent, machine, origin or header
needs the owner to confirm it in Console, which seals the value again. The session host serves the server on loopback beside the
vendor servers it already serves (see
[Sessions](service-connections-v2.md#sessions)). On each call it renders the
header on the machine, sends the request only to that origin over HTTPS,
refuses redirects, and adds the value to the session's redactions. Core
never sees the value.

**Authority.** The grant is the authority. It is bound to the owner, the
agent, the machine, the secret, the origin and the header. Another agent, or
the same agent on another machine, cannot use it. The host checks the grant
with Core at session launch and again while it serves calls, as it does for
service tokens. When it cannot reach Core, it stops serving the server after
a bounded time (proposed: the same hour as service tokens' `use_until`). A
coding tool reads its MCP servers at launch, so a new grant reaches the next
session.

Honest limits:

- **Same OS user.** The host runs as the same OS user as the agent. Hidden
  mode hides the key from casual reads, not from a determined agent with a
  shell. It can read the host's memory or files.
- **The downstream server gets the value.** That is the point of sending it.
- **Hiding a key does not limit what it can do.** The agent can make the
  server do anything the key allows. Use a narrowly scoped key.
- **Only MCP servers in v1.** A broker for arbitrary scripts and HTTP calls,
  and handles an agent passes to tools, are phase 2. Their hard parts: which
  hosts and operations to allow, redirects, and what a handle is bound to.

A pasted-key service connection is not a consumer in v1: the broker on Core
uses its key, so Core would need the value.

### Visible (env or file): for scripts and commands

The machine sets the secret as an environment variable for that agent's
sessions, or writes it to a 0600 file. Scripts and commands can then use it.

- **The model can read it and leak it.** Console says so when the owner picks
  this mode.
- **An environment variable applies to new sessions.** A process's
  environment cannot change after launch, so a secret granted mid-session
  reaches a running session only as a file.
- **Files have a lifecycle.** The host writes each file into a fresh private
  directory (0700) for the session, outside the project folder, and gives
  the agent its path. It deletes the directory when the session ends and
  when the grant is revoked, and at start-up it deletes directories that
  sessions left behind. This covers the files the host writes. Copies the
  agent makes are out of its control.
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
| New sessions | Refused. The host checks the grant with Core at launch. When Core cannot be reached, the session starts without its secrets and says so. |
| Running sessions | Proposed target: end the session. It already had the value; child processes or copies may remain. |
| Requests already started | They finish. |
| Offline machine | No promise until it reconnects. It cannot start a new session with the secret, because the launch check gives no secret when Core cannot be reached. |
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
- **Room posts are scrubbed on the machine.** Core cannot match values it
  cannot decrypt, and values are never sent to Core for redaction. So the
  session host scrubs granted values from what the agent sends through the
  Switch tools it serves (messages, cards, captions) before they leave the
  machine. This does not cover attachments, calls the agent makes to the
  Switch API by another way, or posts from other machines. Switch Trust
  still checks every post.

## Comparison with T3 Code

As we read T3 Code's public source
([pingdotgg/t3code](https://github.com/pingdotgg/t3code) at commit
[`c3c0c17`](https://github.com/pingdotgg/t3code/tree/c3c0c17bf48d490379badcf65b8960048fc29136)).
Sources: [user guide](https://github.com/pingdotgg/t3code/blob/c3c0c17bf48d490379badcf65b8960048fc29136/docs/user/secrets.md),
[`request_secret` result](https://github.com/pingdotgg/t3code/blob/c3c0c17bf48d490379badcf65b8960048fc29136/packages/contracts/src/orchestratorMcp.ts),
[secret store](https://github.com/pingdotgg/t3code/blob/c3c0c17bf48d490379badcf65b8960048fc29136/apps/server/src/auth/ServerSecretStore.ts),
[secret evals](https://github.com/pingdotgg/t3code/blob/c3c0c17bf48d490379badcf65b8960048fc29136/evals/mcp-tool-use/secret-grading.ts).

| | T3 Code | Switch (proposed) |
|---|---|---|
| Storage | Plaintext 0600 files, or a 1Password reference | Sealed to the machine. Core holds ciphertext |
| Intake | Private request card | Private request card, answered in Console |
| Hidden path | One-use reference, used by T3's server tools | Custom MCP server, header rendered by the session host |
| Visible path | A file that lasts 24 hours, plus env from settings | Env or file, per grant |
| Output scrubbing | None found. Relies on model behaviour and evals | Best-effort, on the machine |

## Phases

**v1**

- Console form and the `request_secret` card.
- Sealing to the machine's key.
- Per-agent grants, confirmed by the owner.
- Online grant check at launch. Without Core, the session starts without its secrets.
- Visible delivery (env or file), with reserved names.
- Hidden delivery through custom MCP servers, each bound to one origin.
- Delivery log.
- Best-effort redaction on the machine, in transcripts and room posts.

**Phase 2**

- A general broker for scripts and HTTP (allowed hosts and operations,
  redirects), and opaque handles an agent passes to tools.
- Secrets shared across a workspace (agreed; see decisions).
- Rotation reminders.

## Tests the implementation needs

- Scope tampering: Core changes the origin, header, agent or machine, and the
  host refuses.
- Cross-agent use: another agent, or the same agent on another machine,
  cannot use a grant.
- Offline expiry: a host that cannot reach Core stops serving a hidden
  secret after the bounded time, and starts no session with one.
- File cleanup: visible files are gone after session end, after revoke, and
  after a host restart.

## Decisions so far

From the first review. Still open for discussion.

- **Visible mode is in v1.** The owner picks it per grant, and Console says
  the model can read the value.
- **Lifetime.** A delivered secret lasts for the session, at most 24 hours
  unless the owner sets another limit. A stored secret lasts until the owner
  deletes it, or until an expiry the owner sets. Phase 2 handles follow the
  same rule.
- **Workspace-shared secrets are wanted.** They stay in phase 2.
- **Cloud machines are accepted.** Whoever runs a cloud machine can read its
  secrets. Console says so when the owner grants a secret to an agent there.
- **Keys that never expire get a warning, not a refusal.**

From the implementation review:

- **Without Core at launch, start without the secrets.** The session starts,
  gets no secret, and says so. It is not refused.
- **The request card shows nothing private in the room.** The room sees that
  the agent asked; the name and purpose are in Console or a modal.
- **The modal can take the value.** A tradeoff of security for ease of use:
  the chat platform and Core see the value before Core seals it.
- **The variable name, the stored secret's expiry and the session limit are
  sealed with the value.** So Core cannot rename a secret past the reserved
  names, or extend how long it lasts.

## Open questions

1. **Shared secrets.** Who confirms a shared grant, and how is the value
   sealed for each machine that needs it (one sealed copy per machine)?
2. **Cloud machines.** Who holds each cloud machine's key, and how does the
   owner check its fingerprint?
3. **Phase 2 handles.** What is a handle bound to, beyond the session?
