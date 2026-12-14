# `@switch-console/tooling-e2e`

End-to-end tests for Switch: **real messages through a real Switch server**, and
through a real Mattermost bridge where a scenario crosses one. One package,
five lanes:

- **The fast lane** needs no provider, no Switch Console and no LLM key. The
  harness plays every participant over plain HTTP: it registers throwaway
  agents, creates rooms, posts as agents and as a Mattermost human, and asserts
  on what arrives. It carries no secrets a fork lacks, so it can gate pull
  requests.
- **The provider lane** needs a real agent session (Switch Console or its
  sidecar) attending the room, and checks what that session does: answering,
  asking a question, asking for approval, being interrupted.
- **The browser lane** drives the gateway UI in headless Chromium against the
  same server: signing in, every page in the navigation rail, a room opened
  from the list, signing out, and the role matrix: a real account in each role
  shown exactly the pages the matrix says, in whichever layout the server runs.
  A page that renders but is broken (an uncaught error, a request the server
  failed or refused, an error banner) fails it.
- **The agentic lane** runs the provider lane's real session, but the
  conversations come from scenario files: a model plays the human, and another
  model grades the result against a rubric. Adding a scenario is adding a
  file. See "The agentic lane" below.
- **The explore lane** drives the same gateway UI as the browser lane, but at
  random for a fixed time, with [Bombadil](https://github.com/antithesishq/bombadil).
  Instead of following a script it checks properties every page must keep, in
  every state it reaches. See "The explore lane" below.

Nothing here talks to Switch Console directly. If a scenario passes, an operator
doing the same thing by hand would have seen the same result.

## Running it

The fast lane against a throwaway stack built from this checkout (fresh
Postgres and Mattermost, migrations, switch-core on the host), torn down
afterwards. Needs Docker, `uv`, `jq`, and your local stack stopped:

```bash
just e2e-fast                       # from the repo root
just e2e-fast --keep                # leave the stack running afterwards
just e2e-fast --replicas 2          # two switch-core replicas behind HAProxy
just e2e-fast --replicas 2 -- -t replica-   # only the replica fault scenarios
just e2e-fast -- -t mattermost      # arguments after -- go to vitest
```

`just e2e-browser` does the same for the browser lane. It also builds the
gateway UI from `gateway/` and serves it on :4173 with `vite preview`, whose
proxy sends `/gateway` requests to the server as nginx does in a deployment.
On first run Playwright installs its Chromium.

Its log, JUnit report and the stack's per-run secrets go to `build/e2e/ephemeral/`.
The repository's own `.env` is never read or written.

Against a stack you already have, set the configuration below and run vitest
from this directory:

```bash
SWITCH_E2E_LANE=fast pnpm test
SWITCH_E2E_LANE=provider pnpm test
SWITCH_E2E_LANE=browser SWITCH_GATEWAY_UI_URL=http://localhost:5173 pnpm test   # just gateway-dev
```

With `SWITCH_E2E_LANE` unset every end-to-end scenario is skipped, which is
what `pnpm -r test` and PR CI see. The unit tests (configuration, the read-only
guard, naming, scenario headers) run either way.

Housekeeping after an interrupted run deletes every agent and room on the
Switch server, and archives every Mattermost channel, that is named the way the
harness names things (`e2e-<six-character run id><scope letter>-<role>`) and is
older than the age you give, and nothing else. A name that merely starts with
`e2e-` is not enough: people name their own test agents and rooms that way on a
shared deployment. The age floor is what lets a scheduled wipe of a
deployed environment run while a suite is in progress; make it longer than the
longest run. `0` takes everything, which is only right when nothing else is
running against the server:

```bash
SWITCH_E2E_LANE=fast pnpm cleanup --older-than 120
```

Typecheck: `pnpm typecheck`.

## Layout

| Path | What it holds |
| --- | --- |
| `src/core/` | Configuration, run naming, the read-only guard, scenario headers and admission, lane resolution |
| `src/clients/` | The Switch and Mattermost HTTP clients |
| `src/fixtures/` | Throwaway agents and rooms for a scenario, the bridge-readiness probe, teardown |
| `src/fast/` | Fast-lane scenarios, one file per area, listed in `index.ts` |
| `src/provider/` | The provider lane: Console credential files, the shared agent and channel, the scenarios, `seed.ts` |
| `src/browser/` | The browser lane: the gateway UI driver (`gateway-ui.ts`) and the scenarios, listed in `index.ts` |
| `src/browser/role-matrix/` | The role matrix's scenarios: the accounts and organizations they make (`world.ts`) and the checks against `gateway/src/routes/roleMatrix.ts` (`checks.ts`) |
| `src/explore/` | The explore lane: the Bombadil specification (`spec/gateway.ts`), the trace reader, the property list |
| `src/agentic/` | The agentic lane: scenario files' format, the driver and judge, model calls, spend |
| `agentic/` | The agentic scenarios, one YAML file each |
| `scripts/ephemeral-stack.sh` | The throwaway-stack runner behind the `just e2e-*` recipes |
| `scripts/scan-artifacts.sh` | Fails if a run's output holds one of the secrets the run used |
| `src/ci-summary.ts` | The CI run summary, read from the JUnit report |
| `src/gate/` | The coverage gate |
| `surface/server-surface.json` | The server's operations and gateway routes, generated by `just e2e-surface` |
| `surface/exemptions.json` | What no scenario covers, each entry with its reason, and the backlog |

## Scenarios and their headers

Every scenario, in any lane, carries a header:

```ts
{
  id: 'addressed-delivery',                 // kebab-case, unique across every lane
  covers: ['POST /agents/{agent_id}/message', 'list_rooms'],
  lane: 'fast',                             // 'fast', 'provider' or 'browser'
  environments: ['ephemeral', 'local', 'dev', 'staging'],
  owner: 'platform',                        // a team or role, never a person
  requires: ['mattermost'],                 // what must be configured
}
```

`covers` names agent operations from the registry
(`core/switch_core/bridges/agent/operations/definitions.py`) and HTTP routes
as `METHOD /path/{param}`, with the server's own parameter names. It is what a
coverage gate reads, without running anything. Headers are validated by a unit
test, so a malformed one fails `pnpm test`.

A scenario runs when its lane is the one asked for, the target environment is
in `environments`, and its `requires` are configured. Otherwise it shows as
**skipped, with the reason**, never as passed. Under `SWITCH_E2E_STRICT=1` (how
`just e2e-fast` and CI run) a missing prerequisite, missing configuration or an
unreachable server **fails** the run instead, so a job that ran nothing cannot
go green. The one exception is an environment that deploys no Mattermost on
purpose and says so with `SWITCH_E2E_NO_MATTERMOST=1`: its Mattermost
scenarios skip even under strict mode, and the reason names the setting. A
stack of one server says so with `SWITCH_E2E_NO_REPLICAS=1` (the stack script
sets it), and the replica fault scenarios skip the same way.

A scenario that changes server-global state (a feature flag, say) lists only
`ephemeral`. One that writes anything never lists `prod`.

### Fast lane

Plain code. A scenario gets fixtures that create agents and rooms under names
unique to the run and the scenario, and removes them afterwards whether it
passed or not. A teardown that leaves something behind fails the scenario.

| Scenario | What it drives | Needs |
| --- | --- | --- |
| `addressed-delivery` | One agent addresses another in a room with no bridge; the recipient's notification carries the room, the sender and the addressed flag. | — |
| `unaddressed-history` | Five unaddressed messages arrive in the recipient's room history in the order sent, and none of them as a notification. | — |
| `operations-front-door` | The operations registry over HTTP: it lists the operations, `list_rooms` returns the room, `read_context` returns a message posted in it. | — |
| `mattermost-roundtrip` | A room on the Mattermost bridge: an addressed post from the human reaches the agent, and the agent's reply appears as its bot. | Mattermost |
| `agent-identity` | The human links their chat account by posting the code the gateway issued, and a replaced code confirms nothing; renaming an agent from the gateway and with `!rename-agent` renames its Mattermost bot in place, and mentions follow the new name; `!delete-agent`, confirmed, deletes it. | Mattermost |
| `room-group-paths` | The same subgroup name under two parents: a bare name both share is refused naming each path, the path picks one, and a second group of that name under one parent is refused whatever its case. | — |
| `agent-rooms` | Two agents in a shared room, one also in its own: one request for both agents' rooms lists each once, in the order asked, with those rooms as its own detail lists them, and leaves out an id with no agent. | — |
| `attachment-names` | A file whose name is not latin-1 is posted, listed by `read_context` and downloaded under its own name (`filename*` in `Content-Disposition`). | — |
| `client-mistakes` | An outsider reading a room gets a 403, and a history timestamp that is not ISO 8601 a 400 naming the parameter; never a 500. | — |
| `room-capture` | A room built from a document keeps the package it names, and the room captured back as a document builds a second room with the same package; both rooms delete. | — |
| `follow-ups` | Follow the conversation: an untagged message continuing an exchange the agent just answered, or replying in its thread, reaches it; one after another agent spoke, or after the window, does not; an agent's message follows no one. | Mattermost; ephemeral only, where the stack sets a 20-second window |

If `mattermost-roundtrip` passes and a provider-lane scenario fails, the fault
is in the agent session, not in Switch, the bridge or the harness.

Eleven more run last, and only on `just e2e-fast --replicas 2`: the replica
fault scenarios. Five fault the replica that holds the Mattermost bridge
(`src/fast/replica-faults.ts`):

- `replica-bridge-holder-killed` (`SIGKILL`, a crash) and
  `replica-bridge-holder-stopped` (`SIGTERM`, a deploy). The other replica
  must hold the bridge within a bound derived from the product's own timers,
  and every message must cross the hand-over once.
- `replica-bridge-holder-paused` (`SIGSTOP` past its lease, then `SIGCONT`).
  The paused replica must stop its work, and drop what its sockets buffered,
  once it runs again.
- `replica-bridge-holder-paused-briefly`: the holder is paused past its lease,
  so the other takes the bridge; the other is then paused for less than its
  lease, and the first resumed meanwhile. The rejoining replica, which the
  bridge hashes to, must not take it while the paused holder's lease holds,
  and must get it back once that holder runs again.
- `replica-bridge-holder-drained`: the holder is taken out of HAProxy's
  rotation. It keeps the bridge, and both directions work through the other.

Two hold a client's connection (`src/fast/replica-connections.ts`):

- `replica-agent-connection-holder-killed`: an agent's socket claims a room,
  and its holder is killed. The survivor must read the agent offline within
  the lease and one lease watch, and live again once it reconnects.
- `replica-controller-socket-holder-paused`: an enrolled controller's socket
  is held by a replica that is paused, and the controller opens its
  connection again through the other. Once resumed, the old holder must
  evict its socket as `taken_over`, with nothing after, and an attach with
  the old connection must be refused. The lane turns on `agent_management`
  for this.

Four cut one replica's listening connection, just after its heartbeat and
again each time it reconnects, while the other replica makes a change
(`src/fast/replica-bus-faults.ts`). Each also checks the listener is back
within its first reconnect backoff once the cuts stop:

- `replica-membership-revoked-while-deaf` and
  `replica-controller-revoked-while-deaf`: an agent is taken out of a room, or
  a controller revoked. The agent's post, or the controller's token, through
  the deaf replica must be refused within a held row's TTL.
- `replica-disconnect-while-deaf`: an agent's connection closes on the other
  replica. The deaf one must read the agent offline once its listener
  reconnects, not at the periodic re-check.
- `replica-wakeups-lost-while-deaf`: the bridge's holder has its wake-ups cut
  while an agent posts, five times, spaced across more than a room re-check.
  Each post must reach Mattermost once, within the first backoff.

They act through `src/clients/replicas.ts`, which stops, pauses, starts again
(`scripts/replica.sh`) and takes out of HAProxy's rotation a replica, cuts its
listener (`properties/history/listeners.py`), and undoes every fault after the
scenario, passed or not. `SwitchClient.at` sends requests straight to one
replica's port. Who holds what is read from the database by
`properties/history/ownership.py`, which also reports the timers every wait is
derived from. A full run of the eleven takes about fifteen minutes.

### Browser lane

Each scenario gets a fresh browser context, signed out. What it needs in the
server it creates over HTTP through the same fixtures as the fast lane. Beyond
its own assertions, a scenario fails on anything that went wrong on its pages:
an uncaught page error, a console error, a `/gateway` request the server
answered with a 5xx (or any 4xx once signed in), or an error banner. A
request is blamed on the page that made it, and one the browser cancelled
itself (the page moved on mid-request) is not a problem. A page counts as
loaded once no `/gateway` request has been in flight for half a second; one
still waiting after 15 s is a problem too. A failed scenario's last page is
saved under `screenshots/` in the output directory.

| Scenario | What it drives |
| --- | --- |
| `gateway-sign-in` | The login form signs the admin in, and the app opens on the rooms list. |
| `gateway-every-page` | Every link in the navigation rail opens its page without an error. It follows the rail, so a page added there is visited without this changing. |
| `gateway-room-from-list` | A room made over the API is listed, and its page opens from the list. |
| `gateway-create-room` | The new-room form makes a room with an agent and no bridge, and opens it; the server has it as asked. |
| `gateway-sign-out` | Signing out returns to the login form, and the app stays there. |
| `role-matrix-org-admin`, `role-matrix-workspace-admin`, `role-matrix-member`, `role-matrix-operator` | A real account in the role signs in and is shown what the role matrix says: the rail, each settings menu, every page and settings area opened by URL (the page, or the no-access page), and every redirect followed to where it lands. Pages that open one thing get one the account owns, and must show its name. |
| `role-matrix-two-workspaces` | An admin of one workspace and a member of another in the same organization switches between them with the app's switcher, and each shows the view of the role held there. |
| `role-matrix-two-organizations` | An organization admin who is a member in another organization: the switcher groups their workspaces by organization, the organization's reach makes them an admin of a workspace they are no member of, and the other organization's workspace shows them a member's view. |

None runs against `prod`: a page may write on load, and the browser goes
around the clients' read-only guard.

Signing in lands on Home.

### The role matrix

Who may open each page, role by role, is written down in
`gateway/src/routes/roleMatrix.ts`, from the gateway refactor's target matrix
rather than from the code. Two tests hold the dashboard to it: the gateway's
own `roleMatrix.test.ts` asks the route table with each role's capabilities on
every gateway change, and this lane checks what real accounts are shown. The
server side, every gateway route for every role, is the server's own role
matrix test (`core/tests/switch_core/gateway/role_matrix/`); this lane stays
on the UI.

- **The roles.** An organization admin, who makes the organization; a
  workspace admin and a member, each brought into its first workspace by an
  invitation link; and the platform operator, the harness's own gateway admin,
  entered into that workspace with no role in the organization. Each scenario
  makes its own, signing every account but the operator's up (see "Throwaway
  accounts"), and every name goes through the run's naming helper.
- **The flags.** Every row assumes agent management and cloud machines
  (`hosted_agents`, which getting started on the web follows) are on, so every
  page is there to open. The stack script turns cloud machines on for the
  browser lane, and the scenarios refuse to run without them. A row that needs
  another flag names it, and is checked against the server's flags as they
  are: off, the page says it is not turned on and the menu leaves it out.
- **Only on `ephemeral`.** Accounts and organizations are left behind.
  What the accounts own is removed; the operator's choice of
  workspace for its next sign-in is put back, since the other scenarios sign
  in as the same account.
- **Adding or building a page.** Add or update its row in `roleMatrix.ts` in
  the same change; `roleMatrix.test.ts` fails until the two agree. A page whose
  path names something new (`:somethingId`) also needs that thing made in
  `RoleWorld.objects` and filled in `fill()`; the scenario says so if not.
- **Reading a failure.** A scenario lists every place the dashboard and the
  matrix disagree, as `URL: wanted <path> (<state>), got <path> (<state>)`,
  where the state is `page`, `planned`, `refused`, `not-enabled` or
  `not-found`, and fails on anything that went wrong on a page, as every
  browser scenario does.

## Naming, isolation and the read-only guard

Everything the harness creates is named `e2e-<runId><scope>-<role>`: the run,
a letter per scenario, then what the thing is for (`e2e-k3x9q2a-snd`). Names go
through one helper, so no scenario builds a raw name, and the helper refuses a
name too long for a Mattermost bot username (22 characters) rather than letting
bot creation fail quietly on the bridge.

The harness's agents are created owner-only, like every agent, and the
fixtures open their addressing through the gateway: their senders are other
throwaway agents and an unclaimed Mattermost user, whose messages would
otherwise be refused rather than delivered.

With `SWITCH_E2E_ENVIRONMENT=prod` the clients refuse every request but reads
and logging in before it leaves the process, so a wrong base URL fails a test
rather than writing to production.

### Throwaway accounts

A scenario that needs people besides the harness admin makes them the way
people make theirs, over HTTP: it signs them up (`POST /gateway/auth/signup`),
which puts them in the server's default workspace as plain members, and
brings them into other workspaces with invitation links. Where a scenario
deletes an account, the account deletes itself (`DELETE /gateway/auth/me`).
The harness never uses the operator's account commands (`switch-accounts`,
`switch-orgs`), which run where switch-core runs, so it works against stacks
it cannot shell into.

The server must allow sign-up: `GATEWAY_SIGNUP_ENABLED=true`, with password
sign-in on, no gateway OIDC sign-in and `GATEWAY_SIGNUP_MODE=default_tenant`,
and a `GATEWAY_SIGNUP_MAX_PER_HOUR` above what a run signs up, since the cap
counts every account created. The ephemeral stack starts its server that way.
Against a server that refuses sign-up, a scenario that needs an account fails
saying so. Every such scenario runs only on `ephemeral`.

## Configuration

Values come from the process environment, falling back to a **gitignored `.env`**
beside this file. Never commit one. `just e2e-fast` sets all of them itself.

| Variable | Required | Meaning |
| --- | --- | --- |
| `SWITCH_E2E_LANE` | to run anything | `fast`, `provider` or `browser`. Unset, every end-to-end scenario skips. |
| `SWITCH_E2E_ENVIRONMENT` | yes | `ephemeral`, `local`, `dev`, `staging` or `prod`. Decides which scenarios run, and makes `prod` read-only. |
| `SWITCH_API_URL` | yes | Switch origin — serves both `/agents/…` and `/gateway/…`. |
| `SWITCH_GATEWAY_ADMIN_EMAIL` | yes | Gateway admin account. |
| `SWITCH_GATEWAY_ADMIN_PASSWORD` | yes | Its password. |
| `SWITCH_AGENT_REGISTRATION_TOKEN` | yes | Registration API key; mints the throwaway agents. |
| `MATTERMOST_URL` | for Mattermost scenarios | Mattermost origin. |
| `MATTERMOST_TOKEN` | for Mattermost scenarios | Token of the **human** the harness posts as (a personal access token, or a login session token). |
| `MATTERMOST_TEAM` | for Mattermost scenarios | Team **slug** (e.g. `switch`), not its display name. |
| `SWITCH_E2E_STRICT` | no | `1` turns every "cannot run" into a failure. CI sets it. |
| `SWITCH_E2E_NO_MATTERMOST` | no | `1` declares that the environment deploys no Mattermost, so its Mattermost scenarios skip even under strict mode. Refused alongside `MATTERMOST_*`. |
| `SWITCH_E2E_HAPROXY_ADMIN` | for replica fault scenarios | HAProxy's runtime API in front of two replicas, as `host:port`. With it, `SWITCH_E2E_REPLICAS_DIR` (each replica's `<n>.pid`) and `SWITCH_E2E_REPLICA_LOGS` (each one's `switch-core-<n>.log`) are required too. `just e2e-fast --replicas 2` sets all three. |
| `SWITCH_E2E_NO_REPLICAS` | no | `1` declares that the stack runs one server, so the replica fault scenarios skip even under strict mode. Refused alongside `SWITCH_E2E_HAPROXY_ADMIN`. |
| `SWITCH_E2E_KEEP` | no | `1` leaves agents, rooms and channels behind for inspection. |
| `SWITCH_E2E_SERVER_LOG` | no | The server's log, written with `LOG_FORMAT=json`. When set, a scenario fails if the server logged an error while it ran. The stack script sets it. |
| `SWITCH_E2E_SECRETS_FILE` | no | File to append each credential the server issues during the run to (agent keys, gateway sessions), for CI's scan of the output. The stack script sets it. |
| `SWITCH_GATEWAY_UI_URL` | browser and explore lanes | Where the gateway UI is served. Its `/gateway` requests must reach `SWITCH_API_URL`. `just e2e-browser` and `just e2e-explore` set it. |
| `SWITCH_E2E_OUTPUT_DIR` | explore lane | Where the browser lane saves screenshots of failed pages, and the explore lane its trace (in `explore/`). The stack script sets it. |
| `SWITCH_E2E_EXPLORE_TIME_LIMIT` | no | How long the explore lane explores, e.g. `90s`, `5m` (the default), `1h`. Read only by that lane. |
| `SWITCH_E2E_DRIVER_MODEL` | agentic lane | Exact model id that plays the human, e.g. `claude-sonnet-5`. |
| `SWITCH_E2E_JUDGE_MODEL` | agentic lane | Exact model id that grades the conversation. |
| `SWITCH_E2E_AGENTIC_BUDGET_USD` | agentic lane | What one run may spend, driver, judge and agent together. The run stops once it is reached. |
| `SWITCH_E2E_AGENT_DIR` | provider lane | Working directory of the session under test. When set, the agent's credentials are written into it (see below) and it is sent to Switch as the agent's `repo_dir`. |
| `SWITCH_E2E_MANIFEST` | provider lane | File the setup records its agent and room in, so a second process can reuse them. See "Seeding first". |
| `SWITCH_E2E_REPLY_TIMEOUT_MS` | provider lane | How long a scenario waits for the agent (default 5 min). |
| `SWITCH_E2E_SESSION_TIMEOUT_MS` | provider lane | How long setup waits for a live session (default 2 min). |
| `SWITCH_E2E_AGENT_TYPE` | provider lane | `opencode` (default), `claude-code`, `codex`, `antigravity`, `cursor`, `deepseek-harness`, `copilot`, `pi`, `droid`, `qwen`, `cline`, `goose`, `junie`, `mistral-vibe`, `kiro` or `hermes` — which provider's runtime is under test. The stack script turns on `additional_agent_providers` for the providers it gates. |
| `SWITCH_E2E_QUESTION_MODE` | provider lane | `numbered` or `prose`; the default depends on the agent type, see the `question` row below. |
| `SWITCH_E2E_CONTROLLER_ID` | provider lane | An agent controller to run the agent on. `just e2e-provider` sets it. Unset, a Switch Console session is expected instead. |
| `SWITCH_E2E_PROVIDER_ENV_FILE` | `just e2e-provider`, `just e2e-agentic` | A file of provider keys, handed to the controller as `--env-file`, and to the agentic lane's driver and judge. Leave it unset to use the CLI's own sign-in. |

Mattermost is all or nothing: none of its three variables means "no Mattermost
here"; some of them is reported as a mistake.

# The provider lane

The provider lane needs Mattermost and something that runs a real session for
the agent it registers. There are two ways to provide one.

## On a headless agent controller (`just e2e-provider`)

The unattended way, and the one CI will use. `just e2e-provider` does
everything `just e2e-fast` does, and also:

1. builds `console/packages` and starts the agent controller
   (`console/packages/agent-controller`) on the host. Its credential comes from
   `POST /gateway/management/controllers` and goes in on stdin, never to disk.
   The lane does not start until the controller has connected to Switch; if it
   exits or never connects, the run stops there and prints the controller log;
2. runs the provider lane with `SWITCH_E2E_CONTROLLER_ID` set. Setup creates the
   agent on the controller as the admin (`POST /gateway/management/agents`,
   `auto_approve: false`), retrying only while the server answers that the
   controller is offline or has not reported the provider installed and signed
   in. Any other refusal fails setup at once. Setup writes no Switch Console
   files.

```bash
SWITCH_E2E_AGENT_TYPE=claude-code just e2e-provider
SWITCH_E2E_PROVIDER_ENV_FILE=~/e2e-keys.env just e2e-provider   # an API key instead of a signed-in CLI
```

The provider CLI (`claude`, `opencode`, …) must be installed and signed in for
the user running it, or its key must be in the file `SWITCH_E2E_PROVIDER_ENV_FILE`
names, which the controller gets as `--env-file`. Sessions only inherit the
variables on the allow-list in
`console/packages/agent-providers/src/host/agent-env.ts`. `node
console/packages/agent-controller/dist/cli.mjs doctor` shows what the controller
sees. A run spends real model calls.

Two things differ from a Console session:
- **The agent's own key stops working.** While a controller acts for an agent,
  the server refuses requests made with the agent's own key. So the
  bridge-readiness probe reads the room through a silent second agent, the
  *witness*, and teardown deletes agents by name as the admin.
- **`live` comes early.** Switch reports the agent `live` as soon as the
  controller is connected, before any session exists. The first scenario
  therefore absorbs the session's start-up time.

The controller's log goes to `build/e2e/ephemeral/controller.log`.

## The agentic lane

`just e2e-agentic` sets up what `just e2e-provider` does (one agent on a
headless controller, one Mattermost channel), then plays each file in
`agentic/` against it:

```yaml
id: summarise-the-channel        # kebab-case, the file's own name
owner: platform
covers: [read_context, post_message]
persona: |                       # who the driver plays
  A team member back from a day off, catching up.
goal: |                          # what they want; the driver stops once they have it
  Learn what was decided about the weekly sync and who is doing what next.
room:                            # the scenario's own room (optional; see below)
  instructions: |
    Every reply ends with the line "-- weekly-sync".
setup_messages:                  # posted first, not addressed to the agent (optional)
  - Should we move the weekly sync to Thursday afternoons?
opening: Just got back. What was decided above about the weekly sync?
max_turns: 2                     # human messages, the opening included (1 to 6)
facts:                           # what the replies must show, checked in code (at least one)
  - id: names-the-day
    turn: any                    # first, last, any or every agent reply
    matches: wednesday           # a regular expression, case-insensitive
  - id: invents-no-other-day
    turn: every
    not_matches: monday|tuesday|friday
rubric:                          # what the judge checks, each on its own
  - id: names-the-decision
    criterion: The agent says the sync moves to Wednesday at 10:00.
```

With no `room:`, a scenario runs in the lane's shared room. With one, it gets
a room of its own, provisioned through the gateway's `POST /rooms/from-yaml`
from the same document an agent's `create_room_from_yaml` takes. A scenario
may set `description`, `instructions`, `roles` and `docs`; the harness names
the room and picks its bridge and members (the agent, the bridge's witness
bot, the human). The room is removed afterwards. Its text may not contain a
`{name}` placeholder: the server fills those in a room document and cannot
escape one, so the agent would read something other than what the facts and
the judge are checked against.

A fact's pattern is matched anywhere in a reply, so give it word boundaries
(`\bten\b`, not `ten`, which matches "often"), and prefer `any` to `last`
where the agent may answer in an earlier reply than the final one.

The delivery check matches each driver message to a room message of its own,
in order, after folding spacing and quote style; a leading mention is allowed.

- **The driver** is a model playing the human. After each reply it writes the
  next message from the persona, the goal and the conversation so far, or
  stops once the goal is met. The opening is sent as written, so every run
  starts the same way.
- **The agent** answers in its real session. A reply is finished when Switch's
  status card for the turn says the turn ended.
- **The judge** is a second model. It reads the transcript, including the
  setup messages, and grades each rubric criterion with a reason. It never
  sees the persona, so it grades what was said, not what was meant.

What fails a scenario is what can be decided without a model: the agent did
not reply, its turn ended in an error, a message the driver wrote is missing
from the room's history, a fact does not hold, the server logged an error, or
the run reached its spending limit. **The judge's verdicts do not fail a
scenario**, and the judge is not asked at all once one of those checks has
failed: a grade of a conversation that went wrong mechanically says nothing.
The verdicts are printed per criterion and written, with the transcript, the
facts and the spend, to `agentic/<id>.json` in the output directory. A model's
grade is evidence to read until it has a record of agreeing with people.

The report also names each model and the version of its prompt
(`DRIVER_VERSION`, `JUDGE_VERSION` in `src/agentic/roles.ts`), so verdicts
are compared only between runs that asked the same question. A unit test pins
a hash of each prompt: changing one fails it until the version goes up and the
hash is updated.

Both models are named by exact id, and an answer from any other model is
refused rather than counted. Their calls go through the Claude Code CLI with
its own system prompt, tools, MCP servers and settings all switched off, from
an empty directory, so a developer's setup cannot leak in.

**Spend** is measured, not estimated from a guess:

- the driver and judge calls report their own cost;
- the agent's session is priced from the tokens Switch records for it per
  model (`GET /gateway/tenants/{tenant_id}/usage`), at the list prices in
  `src/agentic/spend.ts`. A model with no price there stops the run rather
  than counting as free.

The run stops before any call that would start beyond
`SWITCH_E2E_AGENTIC_BUDGET_USD`, and its last test fails if the total went
over. CI pins the models and a $2 limit in `e2e.yml`.

What a run costs, measured over four runs of the three scenarios here with
Sonnet 5 in every role: $0.21 to $0.33 a run, about $0.08 a scenario. The
agent's session is nearly nine tenths of it ($0.045 to $0.21 a scenario,
most where it calls tools); the driver and judge together are about $0.01 a
scenario.

## The explore lane

`just e2e-explore` sets up what `just e2e-browser` does, then hands the gateway
UI to [Bombadil](https://github.com/antithesishq/bombadil) for
`SWITCH_E2E_EXPLORE_TIME_LIMIT` (`5m` by default, `10m` in CI). Bombadil
clicks, types, scrolls and navigates at random, and after every action checks
the properties that `src/explore/spec/gateway.ts` exports:

| Property | Holds when |
| --- | --- |
| `noUncaughtExceptions`, `noUnhandledPromiseRejections` | no page throws (Bombadil's defaults) |
| `noConsoleErrors` | nothing calls `console.error` (Bombadil's default) |
| `noErrorBanner` | no page opens with an MUI error alert (one after a click is the gateway refusing random input) |
| `noServerErrors` | the server answers no `/gateway` request with a 5xx |
| `signsIn` | the explorer gets past the login page within 30 s |
| `staysSignedIn` | once signed in, it is never sent back to the login page |
| `listMatchesApi` | the room list page, with its filters at their defaults, counts the rooms the API returns and shows only those |
| `listChecked` | that check reached an answer at least once within five minutes: a run that never got the page settled has checked nothing |

`listMatchesApi` is the one property that reads the API: a custom action
(`checkRooms`) reads the page, asks `/gateway/rooms`, and reads the page again,
and says nothing if the page moved or is loading. A disagreement counts only if
it stays over four looks 750 ms apart, because the page refetches after the
explorer archives a room and the API can be a step ahead. The trace keeps, for
each check, how many reached an answer and why the last one that did not
stopped.

These are the browser lane's rules for a page that renders but is broken,
checked everywhere the explorer reaches rather than on a scripted path. A 4xx
is not a failure here, because random input is supposed to be refused. As in
the browser lane, the server log must stay free of errors for the whole run.

The explorer deletes, archives and renames whatever it finds, so the lane
refuses to run on anything but an ephemeral stack. It cannot sign out, since
that would end the session it is testing, nor click Change password, the entry
next to Sign out, and it acts only once signed in.
Everything else is fair game, including deleting things behind a confirmation
dialog. The lane seeds an agent and two rooms first, so the pages have
something on them.

The explorer signs in from inside the page, using a custom action with the
admin's credentials. Those credentials are written next to a copy of the spec
in a private temporary directory. A session cookie is never passed on
Bombadil's command line, because Bombadil prints its arguments back, and
nothing an action types is a secret, because actions are written to the trace.

**Reading a failure.** The JUnit report has one case for the exploration, one
per property, and one for the server log. A failed property case says when and
on which page the property first failed, what the condition saw, and which
screenshot shows it. Bombadil's own log, `trace.jsonl` and screenshots are
written to `build/e2e/ephemeral/explore/` (`explore/` in the CI artifact). To
step through the run state by state:

```bash
pnpm --dir console/tooling-e2e exec bombadil browser inspect build/e2e/ephemeral/explore
```

**Adding a property.** Export it from `spec/gateway.ts` and add its name to
`src/explore/properties.ts`; a unit test keeps the two lists the same. The spec
runs inside Bombadil, not Node, so it may import only Bombadil's modules and
JSON. It has its own `tsconfig.json`, and `pnpm typecheck` checks it. The
[Bombadil manual](https://antithesishq.github.io/bombadil/) covers
extractors, the temporal operators and action generators.

## Server health and errors

A scenario can pass every assertion while the server logs an error and carries
on: an event loop that catches one bad event, say. Two checks catch that.

- **Readiness.** `GET /health/ready` must answer 200 before a lane runs. Not
  ready means the lane cannot run: it skips, or fails under
  `SWITCH_E2E_STRICT=1`. Each lane's last test asks again, so a run that
  leaves the server unready fails.
- **No errors logged.** With `SWITCH_E2E_SERVER_LOG` set, the harness reads the
  server's JSON log as the lane runs. Each read starts where the previous one
  stopped, and a line the server is still writing waits for the next read.
  - A scenario fails if anything in the lines written while it ran is at error
    level or above.
  - Whatever is logged outside the scenarios also counts: during setup,
    between scenarios (late background work, say), and in the 1.5 s after the
    last one. It fails the lane's last test, "the server logged no errors
    outside the scenarios". The provider lane reads once more after its
    teardown, and fails the run if that teardown made the server log an error.
  - Output that bypassed logging counts when it reads as a failure: a
    traceback, an exception a thread died of, a fatal interpreter error, or a
    task destroyed while pending. Anything else that is not a JSON record (a
    dependency's warning, a stray print) does not.
  - Each harness request carries `X-Request-Id: e2e-<run><scope>-<n>`, which
    the server stamps on every line it logs while serving the request. Each
    error is reported as coming from this scenario's request, another request,
    or background work. That holds wherever the error lands, so a late one
    still names the scenario that caused it.

  - A scenario that causes an error on purpose lists it in
    `expectedServerErrors`: a replica paused past its lease logs that it
    stopped its work. Those are logged as expected, and any other error still
    fails the scenario.

  The stack script starts switch-core with `LOG_FORMAT=json` and sets the
  variable. Against a deployed environment the log is in its log backend, so
  the check is off, and the run's header says so.

## Coverage gate

The coverage gate catches functionality that ships without an end-to-end
scenario. Every agent operation and every gateway route the server has must be
covered by a scenario header (`covers`) or listed in `surface/exemptions.json`.
The gate is an ordinary unit test (`src/gate/coverage.test.ts`), so it runs
on every PR with no server.

- **Where the surface comes from.** The gate reads a committed snapshot of the
  server: `surface/server-surface.json`, written by `just e2e-surface`
  (`scripts/e2e_surface.py`). It lists:
  - every declared agent operation, gated groups included. One definition
    serves both MCP and the HTTP front door, so this is the agent surface
    whichever door an agent uses;
  - every gateway route, with every feature flag on. Each one records what it
    authenticates with (`session`, `operator-token` for the hosted controller's
    machine routes, or `none`) and which feature flags it is mounted behind.

  Every setting the script builds the app with is pinned in the script, so a
  developer's `.env` cannot change the snapshot. Agent management's routes are
  mounted through the same function `Management.install` uses.

  The backend CI job runs the script with `--check`, so a route added without
  regenerating fails there. Once the snapshot is regenerated, the gate fails
  until the new route is accounted for.
- **What counts as covered.** An entry in some scenario's `covers`. Every
  operation name and route is checked against the snapshot, so a renamed route
  or a typo fails as a stale claim. The one exception is agent-bridge routes
  (`/agents/…`), which are not snapshotted yet and are taken on trust.
- **`exemptions.json`** has three lists:
  - `exempt`: deliberately not covered end to end, each with its reason (it
    needs a real third-party sign-in, say).
  - `unauthenticated`: every route that takes no credential, each with the
    reason that is right. A route that loses its session check shows up as
    `none` and fails until someone says why that is fine.
  - `backlog`: what no scenario covered when the gate landed. It only shrinks.
    When a scenario starts covering an entry, the gate fails until the entry is
    removed. Never add to it: a new route needs a scenario or an `exempt` entry
    with its reason.
- **Checks derived from the snapshot.** They count nothing towards coverage,
  but they apply to every new route automatically. Routes left out of the
  OpenAPI document are probed like any other, and routes behind a feature flag
  the deployment has off are skipped: the snapshot names each route's flags,
  and `GET /gateway/feature-flags` says which are on.
  - Every `session` route answers 401 to a request carrying no credential,
    and answers as the API, not with an HTML page. Where the gateway's single
    page app and the API share a host, the app's page comes back for any
    path nothing else routes, so a route that went missing would otherwise
    pass as "a page".
  - A plain member of one workspace is refused another workspace's rooms and
    agents. The lane makes a second workspace with a room and an agent, then
    calls every `session` route whose path parameters it can fill
    (`tenant_id`, `room_id`, `agent_id`, `agent_name`) with that workspace's
    values. 403 or 404 passes; 2xx, 3xx, 5xx or an HTML page fails. Other 4xx
    answers (mostly a body the probe did not send) are listed as
    inconclusive. Reads go first, then writes, then deletes, so a write or
    delete that leaked cannot turn the probes after it into 404s. The prober
    is not the harness admin: a deployment admin may cross workspaces by
    design. The owner of the second workspace and the prober both sign up.
    The room and the agent are removed afterwards, but the workspace and the
    two accounts are left behind, so this runs only on `ephemeral`.

## In CI

`.github/workflows/e2e.yml` defines a run: one lane on a throwaway stack built
from the checkout. Other workflows call it, and it can also be dispatched by
hand.

| When | Lane | Environment | Required check |
| --- | --- | --- | --- |
| Every PR, and every push to main (`pr-ci.yml`) | fast | ephemeral | yes |
| PRs that touch the gateway, the server or the harness, and every push to main (`pr-ci.yml`) | browser | ephemeral | not yet |
| After a merge to main (`e2e-scheduled.yml`) | provider | ephemeral | no |
| Nightly (`e2e-scheduled.yml`) | provider | ephemeral | no |
| A release tag, candidates included (`e2e-scheduled.yml`) | fast; provider; agentic; browser | ephemeral | no |
| By hand (`e2e.yml`, dispatch) | any, including browser and explore | ephemeral | no |

- **Secrets.** An ephemeral fast run generates every secret it uses on the
  runner, so it works the same on a fork PR. Every other run reads its secrets
  from the GitHub Environment `e2e-provider`, which holds `ANTHROPIC_API_KEY`
  and whose protection rules decide which refs may use it: `main`, and the
  release tags (`switch-v*`).
- **Artifacts.** The output directory is uploaded only after it passes two
  scans. The first (`scan-artifacts.sh`) looks for the exact secret values the
  run used: the ones it was configured with, plus every credential the server
  issued the harness during the run (agent API keys, gateway sessions). The
  harness records the issued ones in `SWITCH_E2E_SECRETS_FILE`. The second is
  gitleaks. A file the first scan cannot read fails it. On an ephemeral stack, the env file, the controller's state and
  the agent's directory live outside the output directory, so the output holds
  only logs and the JUnit report.
- **Reporting.** Each run writes a scenario table to the job summary. Reports
  go to the webhook in the repository secret `E2E_NOTIFY_WEBHOOK_URL`:
  - one summary each night;
  - a report when the provider lane fails after a merge;
  - a report for every release tag, pass or fail.

## Against a deployed environment

Runs against the shared deployments are driven from the deployment
configuration, not from this repository's CI: it knows which commit each
environment runs, checks this harness out at that commit, and holds the
environment's addresses and credentials. To run a lane there:

```bash
SWITCH_E2E_LANE=fast SWITCH_E2E_ENVIRONMENT=dev SWITCH_E2E_STRICT=1 \
SWITCH_API_URL=… SWITCH_GATEWAY_ADMIN_EMAIL=… SWITCH_GATEWAY_ADMIN_PASSWORD=… \
SWITCH_AGENT_REGISTRATION_TOKEN=… SWITCH_E2E_SECRETS_FILE=… pnpm test
```

- Give either the three `MATTERMOST_*` variables or `SWITCH_E2E_NO_MATTERMOST=1`.
- The browser lane also needs `SWITCH_GATEWAY_UI_URL`.
- Run one lane at a time per environment and never cancel a run: a cancelled
  run leaves its agents and rooms behind. After each run,
  `pnpm cleanup --older-than 180` removes what interrupted runs left.
- Scan the output for the run's secrets before keeping it: the configured
  ones, and every credential listed in `SWITCH_E2E_SECRETS_FILE`
  (`scripts/scan-artifacts.sh` takes them on stdin).

## With a Switch Console session

The provider lane can also run against a **Switch Console session for the agent
it just registered**. Setup polls the agent's status in the room and refuses to run the
scenarios until Switch reports it `live` (a session is attending the room) or
`dormant` (an auto-session watcher is running and will spawn one on demand) —
otherwise you get four identical timeouts instead of one clear message.

For a session to *be* that agent, the agent's credentials must exist under the
directory the session runs in:

```
<workingDir>/.switch/agents/<agent-name>.json
{ "env": { "SWITCH_API_ENDPOINT": "…", "SWITCH_AGENT_ID": "…", "SWITCH_API_TOKEN": "…" } }
```

beside a `.switch/agents/.gitignore` containing `*`. **The console keys
credentials by agent name within a working directory**, so the same name in a
different directory is a different provisioning and a session started elsewhere
finds nothing. Set `SWITCH_E2E_AGENT_DIR` and the harness writes (and removes)
that file itself, matching `writeNeutralAgentSettingsFs` in
`src/main/core/agents/write-switch-settings.ts`; otherwise add the agent in
Switch Console by hand between setup and the first scenario.

With `SWITCH_E2E_AGENT_TYPE=claude-code` the harness writes two more files into
the same directory, because a Claude Code session runs **as a named definition**
(the SDK's `agent` option) and Claude Code fails a session that names an agent it
cannot find:

```
<workingDir>/.claude/agents/<agent-name>.md      the definition Claude reads
<workingDir>/.switch/config/<agent-name>.json    the committed config it is generated from,
                                                 and where the console reads model/effort
```

Both mirror what `syncAgentConfig` writes when an agent is added through the app.

### Seeding first

The order is forced when the session is auto-started rather than opened by hand:
Switch Console can only start a session for an agent that is already in its
database, and it reads that database at launch. So the agent has to exist before
the console starts, and the console has to be up before the first scenario
posts — three steps, in three processes.

`src/provider/seed.ts` is the first of them. It does exactly what `beforeAll` does —
register the agent, create the room and channel, write the credentials — and
records the result in `SWITCH_E2E_MANIFEST`, above all the agent's API key,
which registration returns exactly once:

```bash
SWITCH_E2E_LANE=provider SWITCH_E2E_MANIFEST=/tmp/e2e.json SWITCH_E2E_AGENT_DIR=/tmp/e2e-work \
  node --experimental-strip-types src/provider/seed.ts
# add the agent to the console's database, pointed at that working directory,
# with provider_config {"version":"2","providerId":"opencode","values":{}};
# start Switch Console
SWITCH_E2E_LANE=provider SWITCH_E2E_MANIFEST=/tmp/e2e.json SWITCH_E2E_AGENT_DIR=/tmp/e2e-work \
  pnpm test src/provider
```

For Claude Code, add `SWITCH_E2E_AGENT_TYPE=claude-code` to both commands and
give the database row `provider_id` `'claude'` with
`{"version":"2","providerId":"claude","values":{}}`. The
row's `name` must be the Switch agent's name, because that name is also the
definition the session is launched as.

For Codex, use `SWITCH_E2E_AGENT_TYPE=codex` and `SWITCH_E2E_QUESTION_MODE=prose`,
with `provider_id` and `providerId` both `codex`. The normal Codex mode does
not expose its native question tool; the prose scenario verifies the room
round trip without claiming to test a native question card.

Setup finds the manifest, reuses what is in it rather than registering a second
agent, and deletes it during teardown — so a manifest never outlives its room.
A manifest missing a field this version records (one written by an older
harness, say) fails setup with instructions to clean up and seed again, rather
than being half-used.

## The provider scenarios

| Scenario | What it drives | Passes when |
| --- | --- | --- |
| `greet` | An addressed message reaches a session and its answer comes back. | The bot posts `SWITCH_E2E_OK`. |
| `question` | Two turns: the agent asks, the human answers in the channel, the agent uses the answer. | The bot offers `red`/`green`/`blue`, then replies `green` after the answer. |
| `approval` | A tool call the session is not pre-authorised to make. | The bot posts an approval card, answering it with `<handle> 1` allows the call, the bot replies `done`. |
| `interrupt` | `!interrupt @agent-name` cancels a running local shell command after its start marker is verified. | No completion marker appears after the command’s 90-second lifetime (observed for 95 seconds). Requires `SWITCH_E2E_AGENT_DIR` on this machine. |
| `card-answer-refused` | With the agent open only to its owner, a person who is not the owner answers its approval card, then the owner does. | The Switch admin bot tells the other person in the card's thread that the answer did not land and the command does not run; after the owner's answer the bot replies `done`. Ephemeral and local only: the other person signs up on the spot. |
| `template-agent` | A template creates a managed agent on the controller and a Mattermost room with it in it. | The run reports the agent on the controller and listening, and it answers `SWITCH_E2E_OK_TPL` in the new channel. Requires an agent controller. |

`question` is the one a one-shot reply cannot fake: it only passes if the session
is still alive and still connected when the second message arrives.

It has two modes, because the relay it exercises needs a native ask-the-user
tool and not every provider offers one. In `numbered` mode the agent must use
that tool, and Switch relays it into the room as a request card numbering the
options (`… request \`A1\` … 2. green …`). The answer goes back as `A1 2`, a
plain message naming the card's handle, and the card is what proves the relay
path was taken. In `prose` mode the agent asks in an ordinary message and is answered
with `@agent green`; the two-turn round trip is still proved, the relay is not.
Agent types default to `numbered`, except those whose conformance runs found no
such tool over their protocol (`PROSE_QUESTION_AGENT_TYPES` in `src/core/env.ts`:
DeepSeek Harness, Copilot, Pi, Droid, Cline, Goose, Junie, Kiro and Hermes), which
default to `prose`. `SWITCH_E2E_QUESTION_MODE` overrides either way, for a
provider or CLI version that differs.

`approval` is the most tightly coupled to the new runtime. An OpenCode agent's
registered profile declares **no `pre_invocation_mediation`**, so the prompt does
not come from Switch mediating the call — it comes from the console relaying
OpenCode's own permission request into the room. Run the session without
auto-approve.

`interrupt` for OpenCode is `command_capabilities.interrupt = "session_dependent"`:
it works only while Switch Console is driving the session and can write to it. A
standalone `opencode` answers that it cannot be interrupted, and the harness
reports that as a failure rather than a pass.

## Verified endpoints and payloads

Everything below was exercised against a live Switch + Mattermost stack.

### Switch gateway — **cookie auth, not bearer**

```
POST {SWITCH_API_URL}/gateway/auth/login   {"email": "...", "password": "..."}
  -> 200, body is the session user; the credential is a `switch_auth=…` cookie
     in Set-Cookie. Node's fetch has no cookie jar, so it is replayed as a
     `Cookie:` header on every later /gateway call.
GET    /gateway/collaborations            -> [{id, bridge_type: "mattermost", is_default}]
GET    /gateway/rooms                     -> [{id, name, bridge_id, bridge_type, archived}]
                                             (no external_channel_id here)
GET    /gateway/rooms/{id}                -> + external_channel_id, matrix_room_id,
                                               agent_ids, agent_statuses
POST   /gateway/rooms                     {name, description, bridge_id, agent_names,
                                           user_names, channel_type: "channel_public",
                                           internal_only: false}
                                          -> RoomDetail; the bridge creates the
                                             Mattermost channel and adds the bot
DELETE /gateway/rooms/{id}
DELETE /gateway/agents/by-name/{name}      (admin teardown, no agent key needed)
POST   /gateway/management/agents          {"name","description","controller_id","desired_state":"running","definition"}
       -> {"agent_id":"…","name":"…",…}; 409 {"error":{"code":"controller_offline"|"provider_not_installed"|"provider_login_missing",…}} until the controller is ready
PUT    /gateway/agents/{id}/addressing-policy  {"policy": null} -> anyone may address it
POST   /gateway/rooms with internal_only: true and no bridge_id -> a room with no channel
```

### Switch agent bridge

```
GET  /health                                      -> {"status":"ok"}
POST /agents/register-known                       Authorization: Bearer <registration token>
     {"agent_type":"opencode","name":"e2e-opencode-<id>","description":"…",
      "options":{"auto_session":true,"repo_dir":"…"}}
     -> {"id":"…","api_key":"…"}
     Also mints the agent's Mattermost bot, via create_agent_identity on every
     collaboration bridge.
GET  /agents/{id}/notifications?timeout=<s>       Authorization: Bearer <agent api_key>
     -> 204 when nothing, else {"events":[…]}; addressed messages only, and it
        does not drain the per-room queues a live session polls.
GET  /agents/{id}/rooms/{room}/history?limit=     -> {"events":[{sender,sender_name,body,timestamp}]}
                                                     includes UNaddressed chatter
POST /agents/{id}/message                         {"room_id":"…","content":"…"}
     -> {"ok":true,"event_id":"$…"}
POST /agents/{id}/watch/heartbeat                 the auto_session "I am watching" beat
GET  /agents/{id}/ops                             -> {"operations": {<name>: {…}, …}}  the registry, keyed by name
POST /agents/{id}/ops/{operation}                 body = the operation's arguments
     -> {"result": …}. Operations that act on "the room you are connected to"
        need a live connection; those taking the room as an argument do not.
DELETE /agents/{id}                               agent's own key only, not the registration token
```

A notification event's text is **`payload.body`**, not a top-level `content`:

```json
{ "type": "message", "room_id": "…", "bridge_id": "…", "channel_type": "channel_public",
  "payload": { "addressed": true, "sender": "@switch-mattermost-…-user:localhost",
               "sender_name": "user", "message_id": "$…", "body": "@agent hello",
               "timestamp": 1788523694233, "thread_id": null, "attachments": [] } }
```

### Mattermost

```
GET    /api/v4/users/me
GET    /api/v4/teams/name/{slug}
POST   /api/v4/channels                  {team_id, name, display_name, purpose, type:"O"}
                                         (team_id in the BODY — POST /teams/{id}/channels 404s)
GET    /api/v4/teams/{team_id}/channels?per_page=200
GET    /api/v4/channels/{id}
DELETE /api/v4/channels/{id}             archives it
GET    /api/v4/users/username/{name}     an agent's bot: username === agent name, verbatim
POST   /api/v4/channels/{id}/members     {user_id, channel_id}
POST   /api/v4/posts                     {channel_id, message, root_id}
GET    /api/v4/channels/{id}/posts?since=<ms>   -> {order:[…newest first…], posts:{…}}
```

### Addressing and commands, as they work on Mattermost

- Address an agent with `@<agent-name> <text>` — the bot's username is the agent
  name verbatim, so the mention and the account are the same string.
- Control commands take the `!` form and **require a target**:
  `!interrupt @<agent-name>` (Slack's equivalent is `/interrupt`). A bare
  `!interrupt` addresses nobody and the admin bot says so. `!interrupt-all-agents`
  is the room-wide form. The same shape applies to `!reset` and `!compact`.
- Agent names must be valid Mattermost usernames — lowercase, 3–22 characters,
  `[a-z0-9._-]` — because they become bot usernames. The naming helper
  (`src/core/run.ts`) enforces it.

## Two traps this harness works around

**1. Adding the first bot to a new channel creates no room.** The documented
route — create a Mattermost channel, add the agent's bot — relies on the adapter's
`_handle_user_added`, which runs on an agent bot's *own websocket*. A brand-new
channel has no agent in it, so nobody witnesses the first join and no room is ever
created. Verified: adding one bot to a fresh channel produced nothing for 120 s;
adding a *second* bot immediately produced
`Auto-created channel_public room … for Mattermost channel …`, witnessed by the
first bot's socket. The harness therefore creates the room from the gateway and
lets Switch provision the channel, which is deterministic.

**2. The bot's websocket opens after the room exists.** The server log shows
`Websocket authentification OK` arriving *after* `Created room …`, and a message
posted in that window is dropped silently. Setup blocks on
`waitForBridgeReady()`, which posts an **unaddressed** probe and reads it back
through the agent's room history — proving Mattermost → Switch delivery without
putting an `@agent` mention on the wire, so it cannot spawn a session or consume a
turn.

## One thing worth knowing about false passes

Switch posts its "I'm not online in this room" onboarding notice **as the agent's
own bot account**, not as the Switch Admin bot. Any scenario that accepts "some
post from the bot" therefore passes with no session running at all. Those phrases
are listed in `NO_SESSION_MARKERS` (`src/provider/scenarios.ts`), never count as a match,
and are reported as "no live Switch Console session" rather than as a timeout.
Keep that list in step with the wording in
`core/switch_core/gateway/known_agents.py` and
`core/switch_core/bridges/agent/commands.py`.
