# Switch agent controller (headless)

`switch-agent-controller` runs the Switch agents that Management assigns to this
machine and reports their status. Run one per machine. It is the headless half of
"agent management and agent controllers v1". The design is in
`docs/design/agent-controllers-v1.md`, and the wire contract in
`docs/design/controller-contract-v1.md`.

Each assigned agent runs as an agent host inside the controller's process, the
same agent host code (`runAgentHost` from `@switch-console/agent-providers`) Switch
Console runs for its own agents. Its sessions are the controller's child
processes, started from the shared-host bundle
(`@switch-console/agent-providers/shared-host-daemon`). The controller decides what
runs, and the agent hosts do the running.

An agent whose definition asks for `isolation: "isolated"` runs instead as an agent
host in a process of its own (the shared-host bundle with `--ensure-watch`, as Console
runs an agent on an SSH host). It hears its events on the controller's **hub**, the
same one in-process agent hosts use, over a WebSocket on the relay's port, and it is
not stopped when the controller exits: it reconnects when the controller is back.
Changing an agent's isolation restarts it the other way.

On Linux, a controller set up for it runs every agent, whatever its isolation, as
a Linux user of its own under systemd, seeing only its own directory: see
[Each agent as a Linux user of its own](#each-agent-as-a-linux-user-of-its-own).

The controller holds **one** connection to Switch, a WebSocket, for all of its agents and hands
each shared agent's events to its agent host directly. Each agent host makes its calls to Switch
through a **local relay** on a loopback port, which adds the controller's
credentials. No agent holds a Switch credential: each is given a token that only the
relay accepts.

## Requirements

- macOS, Linux or Windows 10/11. On Windows the controller is meant to run with
  Switch Console, which starts it; see [On Windows](#on-windows).
- Node 22.13 or later. The store uses the built-in `node:sqlite`.
- Each provider CLI the agents use, installed on `PATH` and signed in as the user
  the controller runs as (`claude`, `codex`, `opencode`, `agent`/`cursor-agent`,
  `agy`, `pi`, `kiro-cli`, `vibe-acp`, `junie`), or its API key in the `--env-file` the controller runs with.
- A Switch server. Behind a proxy or ingress, `/v1` must reach switch-core
  (the Helm chart routes it).

## Install

Each `switch-agent-controller-v*` release on GitHub carries one npm package, the CLI
and the shared-host bundle it runs agents with, with no dependencies. The gateway's
Devices page shows the one command that installs it, enrolls the machine and starts
it as a service:

```bash
curl -fsSL https://raw.githubusercontent.com/sandbox-quantum/switch/main/console/packages/agent-controller/install.sh \
  | sh -s -- --server https://switch.example.com --code <code>
```

Without `--server` and `--code`, `install.sh` only installs. `--data-dir <dir>`
keeps the controller's state in that folder rather than the default one.

It installs with `npm install --global`, into npm's global prefix. When the user
cannot write there (Node from the system's packages installs into `/usr`), it
installs into `~/.local` instead, without changing npm's settings, and says so
if `~/.local/bin` is not on the PATH; the service runs the controller by its
full path either way. `switch-agent-controller update` installs into the same
prefix the running controller came from. `install.sh`, `update` and the
controller's own updates install only a release signed with a key built into
them (see [Release signing](#release-signing)), with `npm install
--ignore-scripts`. The package can also be installed directly, `npm install
--global --ignore-scripts <the release's .tgz URL>`, but that checks no signature:
check it yourself first, as `install.sh` does.

From a checkout, build the workspace packages
(`pnpm install && pnpm -r --filter './packages/**' run build` from `console/`) and
run `node packages/agent-controller/dist/cli.mjs`; `pnpm --filter
@switch-console/agent-controller run package` builds the release package into
`dist-package/`.

## Enroll and run

Create a one-time enrollment code in Switch. It is valid for 10 minutes. Then:

```bash
switch-agent-controller enroll \
  --server https://switch.example.com \
  --code <code> \
  [--name build-box] [--description "The build box in the office"] [--data-dir <dir>] \
  [--secret-store keychain|secret-service|file]

switch-agent-controller install-service [--data-dir <dir>] [--workspace <[server/]id or name>] [--env-file <path>]
switch-agent-controller run [--data-dir <dir>] [--workspace <[server/]id or name>] [--env-file <path>]
switch-agent-controller status [--data-dir <dir>] [--workspace <[server/]id or name>]
switch-agent-controller sealing-key [--data-dir <dir>] [--workspace <[server/]id or name>]
switch-agent-controller set-info [--name <name>] [--description <text>] [--data-dir <dir>] [--workspace <[server/]id or name>]
switch-agent-controller doctor [--data-dir <dir>] [--workspace <[server/]id or name>] [--env-file <path>]
switch-agent-controller update [--check]
```

- `--server` is the agent bridge URL, and it must be `https`. Plain `http` is
  accepted only for a loopback server. Agents never see it: they reach Switch
  through the controller's relay.
- `--name` defaults to the host name.
- `--description` says what the machine is for (optional, at most 500
  characters). Its owner sees it in the gateway's Devices page, where both the
  name and the description can be changed later, and so do the agents allowed
  to manage agents for that owner.
- `set-info` changes the machine's name and/or description on the server after
  enrollment, with this controller's own credential, and records the new name
  in the data directory. Give `--name`, `--description` or both; `--description ""`
  clears the description. The limits are enrollment's (a name of at most 200
  characters, not blank). It needs the credential in the data directory, so a
  controller whose credential is handed over with `--credential-stdin` is
  renamed in the gateway instead. It can run while `run` does.
- `status` reads only local state. It makes no network call.
- One machine can be enrolled in several workspaces: run `enroll` again with a
  code from the other workspace. See
  [Several workspaces on one machine](#several-workspaces-on-one-machine).
- Logging goes to stderr. Set the level with `SWITCH_CONTROLLER_LOG_LEVEL`
  (`debug`, `info`, `warn`, `error`; the default is `info`).
- Outside a box, `SWITCH_MAX_AGENT_HOSTS` and `SWITCH_MAX_LIVE_SESSIONS` set
  how many agent hosts the machine runs and how many sessions are awake at
  once. Neither is limited unless set. An agent past the first reports
  `failed` with `capacity_exceeded` until another stops. A room message past
  the second waits, and its room is told; it is let go with a line after 10
  minutes, or when 20 messages already wait. An idle session stays awake for
  a day and is not parked to make room, so set the second with that in mind.
- Exit codes:

  | Code | Meaning | Restart? |
  |---|---|---|
  | `0` | Stopped by SIGINT/SIGTERM, or the command finished. | No |
  | `1` | An error that may pass: the network, the server, or a crash. | Yes, with backoff |
  | `2` | A configuration error that starting again unchanged cannot fix. | No, not until the configuration changes |
  | `3` | The server revoked this controller. | No: it must be enrolled again |
  | `4` | Another instance of this controller, with the same identity, opened the controller stream after this one, which took it over. | No |
  | `5` | The server does not speak this controller's protocol (`protocol_unsupported`). | No: update the controller |
  | `6` | The server knows no controller by this credential (`invalid_credential`): it was replaced, or its key was deleted. | No: enroll again |
  | `7` | It installed the release Switch names and is restarting into it (see [Updates](#updates)). | Yes, at once |

  Code `2` covers: an unknown command, option or missing argument; a server
  URL that is not one, or is plain `http` to a host that is not loopback; a
  data directory that belongs to another controller identity, or whose store
  a newer controller wrote; a shared-host bundle that is missing, not a file
  or unreadable; an unsupported platform; a data directory that
  holds no identity, or no credential (revoked earlier and wiped, or never
  enrolled); `set-info` with nothing to change, or a name or description past
  the limits; and with `--credential-stdin`, a credential that does not arrive
  (stdin is a terminal, closes empty, holds more than one token, cannot be
  read, or stays open past 10 s). The reason is the last line on stderr,
  prefixed `switch-agent-controller: `. Once the controller is running,
  failures talking to Switch are retried inside the process and do not end
  it.

### Stopping the controller and its agents

Stopping the controller does not always stop its agents. Their lifetime depends
on how this machine runs them:

| Agent runtime | When the controller stops |
|---|---|
| Shared agents in the controller's process (the default) | Their agent hosts and sessions stop with it. The next `run` starts them from their saved journals and resumes events from the last confirmed cursor. A session that was mid-turn is reported as interrupted; the next message resumes its conversation. |
| Isolated agents in detached processes | Their agent hosts survive. The controller's hub and relay close; the hosts retry the hub and reconnect when the controller returns. Stopping the controller alone does not stop these processes. |
| [Each agent as a Linux user of its own](#each-agent-as-a-linux-user-of-its-own) | The agents' systemd units survive, for both shared and isolated definitions. Stopping the controller service alone does not stop those units. |

To stop an agent while keeping the controller enrolled, set the agent's desired
state to `stopped` in Management and let the connected controller apply it before
stopping the controller. Removing the agent from the machine's assignment also
stops it and removes its relay access. These are agent changes, not controller
shutdown: the controller must be running and connected to receive them.

Revoking the controller is different again. When it receives the revocation, it
turns every agent off, deletes their relay credentials and its own credential,
and exits with code `3`. A controller that is offline cannot apply that change
until it reconnects.

An agent host that fails is started again on its own, after 2, 4 and 8 seconds; a fourth
failure within ten minutes is recorded, and the agent stays down until a new
revision or an explicit restart. The other agents are not affected. An agent host left
running as a separate process by an earlier version of the controller is stopped
before this one starts its own.

### As a service

`install-service` runs the controller as a service of the user who runs it: a
systemd user unit on Linux (`~/.config/systemd/user/switch-agent-controller.service`,
log with `journalctl --user -u switch-agent-controller`) or a launchd agent on macOS
(`~/Library/LaunchAgents/com.switch.agent-controller.plist`, logging to
`controller.log` in the data directory). It starts at once and at each login. On
Linux it also starts at boot and survives logout only with lingering on
(`sudo loginctl enable-linger <user>`), which it says when it is off. The service
keeps the `PATH` of the shell that installed it, so the provider CLIs found then are
found by the service. A data directory other than the default gets a service name
with a hash of its path, so two controllers on one account each get their own.
The service runs the controller through `<data dir>/releases/current`, which
`install-service` points at the npm install it was run from (see
[Updates](#updates)). `uninstall-service` stops and removes it, and the releases it
installed, and keeps the enrollment.

On Linux without a systemd user manager (some containers and minimal VMs),
`install-service` refuses. Run `run` under your own supervisor instead, with the
restart rules below. It refuses on Windows too.

### On Windows

The controller runs natively on Windows, without WSL. Switch Console starts it
and stops it, so it is not installed as a service there: `install-service`
refuses, and a controller started by hand is run with `run`. Its data lives in
`%LOCALAPPDATA%\Switch\agent-controller` (Console keeps its own under its app
data), whose access list it sets to the current user and the system alone.

- Provider CLIs are found on `PATH` with `PATHEXT`, so `claude.exe` and an npm
  install's `codex.cmd` both count.
- Antigravity has no Windows build, so it is reported as not installed.
- `--agent-runtime separate-user` is Linux only.
- An agent's shell setup is refused: it is a POSIX shell snippet.
- Stopping an agent host asks it over its IPC channel or a stop file in its
  state root, since Windows has no catchable SIGTERM. Process identity and
  cleanup after a crash go through PowerShell's CIM cmdlets.

### Environment for the agents

`--env-file <path>` (on `run` and `install-service`) reads `NAME=value` lines,
as systemd's `EnvironmentFile=` does for the common cases (comments, blank lines,
`export `, single or double quotes), into the environment the agents inherit:

```bash
# Claude Code on Vertex AI, signed in with `gcloud auth application-default login`
CLAUDE_CODE_USE_VERTEX=1
ANTHROPIC_VERTEX_PROJECT_ID=my-project
CLOUD_ML_REGION=us-east5
```

Sessions inherit only the provider variables Switch knows (API keys, base URLs,
model overrides, and the Vertex AI, Bedrock and Google Cloud settings), plus the
basics a CLI needs. The file is read once at start; restart the service after
changing it.

### What this machine allows its agents

An agent's definition comes from the Switch server, so whoever can edit it there
(or the server itself) decides what it asks for. Two things are applied only once
this machine's own user has allowed them for that agent, whatever the definition
says:

- **Running without approvals** (bypass: the definition's `auto_approve`, or a
  Claude Code `permissionMode` of `bypassPermissions` or `dontAsk` in its advanced
  configuration). Until it is allowed, the agent runs and asks for approval, with
  that permission mode left out, and its status tells Switch why.
- **A directory outside the workspaces folder.** Until it is allowed, the agent is
  refused as `definition_invalid`, with the command that would allow it. A
  directory in the data directory is refused whatever is allowed.

```bash
switch-agent-controller allow <agent-id> --bypass
switch-agent-controller allow <agent-id> --directory ~/src/app   # and everything inside it
switch-agent-controller allow --every-agent --directory /srv/repos
switch-agent-controller disallow <agent-id>                     # everything it was given
switch-agent-controller policy                                  # what is allowed now
```

What is allowed is kept in `device-policy.json` in the data directory (mode 0600)
and never sent to Switch. A running controller applies a change within seconds:
taking bypass away restarts the agent's sessions with approvals once their turn
ends, and taking a directory away stops the agent. Switch Console keeps this file
for the controller it runs, and asks its user the first time an agent asks for
either. Agents run as Linux users of their own (below) are contained by their
units instead, and need neither.

### Each agent as a Linux user of its own

By default every agent runs as the user the controller runs as, so an agent can
read the controller's files, its credential and the other agents' files. On Linux
with systemd and polkit, each agent can instead run as a Linux user of its own,
which sees only its own directory. Set it up once, as root, after enrolling:

```bash
sudo npm install --global --ignore-scripts <the release's .tgz, its signature checked>   # Node and the controller system-wide
switch-agent-controller enroll --server https://switch.example.com --code <code>
sudo switch-agent-controller install-service --separate-users [--env-file /etc/switch/agents.env]
```

`install-service --separate-users` runs as root and sets up, for the user who ran
`sudo` (or `--user <name>`) and the data directory (`--data-dir`, by default that
user's default one):

- a pool of system users, `sa<uid>-01` … (16 by default, `--agent-users <n>` up to
  99), all in a group of their own, `switch-agents-<uid>`;
- two systemd template units that run an agent as one of them:
  `switch-agent-<uid>@.service`, and `switch-agent-<uid>-codex@.service` for
  Codex agents (see the system call filter below);
- a polkit rule that lets the controller's user start, stop, restart and reset
  those units and nothing else, so the controller itself never needs root;
- the agents' directories, in `/var/lib/switch-agents/<uid>` (`--agents-dir`);
- the controller as a system service of that user,
  `switch-agent-controller-<uid>.service`, run with
  `--agent-runtime separate-user` and the agents' group as a supplementary group,
  so it can read what its agents write. Like its agents, it cannot reach the
  cloud instance metadata address, gain privileges or change the kernel's
  settings or the clock. It replaces the user service, which must be
  uninstalled first;
- a releases directory, `/var/lib/switch-agent-controller-<uid>/releases`
  (`--releases-dir`), owned by the controller's user and readable by everyone,
  where the controller installs the releases Switch names (see
  [Updates](#updates)). The controller's unit runs
  `<releases>/current/lib/node_modules/switch-agent-controller/cli.mjs` and the
  agents' units run the shared-host bundle beside it, so both follow `current`.
  The setup points `current` at the release it runs from (for example
  `/usr/lib` after `sudo npm install --global`) only when `current` is missing,
  names no readable release, or names an older one: running it again with the
  same or an older release keeps an update applied since. The directory must not
  be under a home, the data directory or the agents' directories, which agents
  cannot reach. A controller run from a checkout gets none.

The setup is written to `/etc/switch-agent-controller/separate-users-<uid>.json`.
Running the setup again rewrites everything and adds agent users. `sudo
switch-agent-controller uninstall-service --separate-users` stops the controller
and its agents, then removes what the setup made except the agents' directories
and the releases directory.

Each agent claims a free user from the pool when it is first started, and runs as
`switch-agent-<uid>@<NN>.service` (a Codex agent as
`switch-agent-<uid>-codex@<NN>.service`). systemd restarts an agent host that
crashes. The agent:

- sees only its own directory, always at `/var/lib/switch-agents/<uid>/agent`,
  whichever user it runs as, with its `home` and its `workspace` in it. The
  controller reports that path as its workspaces folder, so an agent created
  with no directory works in a folder named after it there. A definition naming
  a directory outside it is refused (`definition_invalid`);
- cannot see the home directories, the controller's data directory, the other
  agents' processes, or the cloud instance metadata address, and the rest of the
  system is read-only to it;
- gets its relay credentials and the provider settings from the controller's
  environment (the `--env-file`) through systemd, never the controller user's own
  provider logins in its home. Give each provider an API key or a token, for
  example `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`, or give the
  machine a login from Console (see
  [Provider logins given to the machine](#provider-logins-given-to-the-machine)).
  `doctor` checks the providers the way an agent would see them;
- may use at most 75% of the machine's memory (`MemoryMax`) and 4096 processes
  and threads (`TasksMax`), so one runaway agent is stopped inside its own unit;
- may make only the system calls in systemd's `@system-service` set; any other
  fails with `EPERM`. Codex's units also allow `@mount` and `@sandbox`, which
  the sandbox Codex runs its commands in (a bubblewrap) needs. A setup made by
  an older release has only the first template, with no filter, and Codex
  agents run as that until the setup is run again.

Node, the controller and the provider CLIs must be installed outside the home
directories (`/usr`, `/usr/local` or `/opt`), where the agents can reach them; the
setup and the controller refuse what is not. An agent removed from the machine
frees its user, and its directory is moved to `released/<agent id>` under the
agents' directory, where it is picked up again if the agent comes back. Before an
agent starts, root hands it back the files in its directory that another agent
user owns, so an agent can move from one user to another. Only files in the
agents' group are handed back.

When every user in the pool runs an agent, the next agent fails with
`capacity_exceeded` until the setup is run again with a larger `--agent-users`.
Agents' units keep running when the controller stops, as isolated agents do.
`status` run in a shell without the agents' group shows each agent's unit state
only.

### Provider logins given to the machine

A machine with no login of its own for a provider (a cloud machine, a fresh SSH
host) can be given one by its owner, on demand, at any time after it is up.
`enroll` makes an X25519 keypair, keeps the private half in the secret store
(`sealing-key`) and sends the public half to Switch. A controller enrolled
before this registers its key once, when it next runs. Console seals the login
to that key before sending it, so Switch stores and relays only ciphertext it
cannot open.

Console does not take the key on Switch's word alone, since a server that
swapped in its own key could open the login:

- For an SSH host it runs the controller on, Console reads the key on the host
  (`switch-agent-controller sealing-key`, which prints the public half and its
  fingerprint as JSON and never makes a key) and refuses another from Switch.
- For any other machine, Console pins the key the first time it seals a login
  to it, and refuses to seal to a different one until its owner trusts the new
  key. Switch keeps one key per controller, and enrolling again makes a new
  controller, so a pinned machine whose key changes is suspect.
- This computer's own controller is handed its credential and its keypair
  together (`--credential-stdin --sealing-key-stdin`): Console keeps the
  keypair in its encrypted secrets store across starts, and seals a login
  given to this computer (the key form in Meet switch-buddy and Settings → AI
  providers) to that key alone, whatever Switch reports.

Console shows the key's fingerprint where the login is given. `enroll` prints
it (`Login key:`), and `status` shows it, so it can be checked on the machine.

Switch then queues a `provider.login` operation. The controller fetches the
login, opens it, checks the provider signs in with it, and reports the result.
Console shows that result: the operation fails with `login_rejected` when the
provider turns the login down before it ever signed in here (the provider is
then reported `auth: "missing"`, saying the login was not accepted, and the
give form in Console and on the web takes it back), `provider_login_expired`
when a login that signed in no longer does or its check cannot confirm it, and
`provider_login_missing` when there is none. From then on the provider is
reported ready with `auth_source: "sealed"`.

On a box, a login can also be checked before it is given: Switch queues a
`provider.check_login` operation carrying the sealed login, and the controller
opens it, keeps nothing of it, and answers with the verdict alone (it succeeds,
or fails with `login_rejected` or `login_not_checked`). A Codex API key is
checked by listing OpenAI's models with it through the box's proxy, a Vertex
AI login by asking Google for a token; neither passes on anything the provider
said. Switch Cloud's web page checks an OpenAI key this way before giving it,
so a key OpenAI turns down never replaces one that works.

- The machine's own login comes first. A given login is used only for a
  provider the machine has none for, on `PATH` or in the `--env-file`.
- An agent using a given login gets it with its relay credentials. Its token
  (Claude, Cursor) goes in its environment, and its file (Codex, OpenCode,
  Antigravity) is written by the agent host in its own state. The agent runs in
  a process of its own, as a separate user under `--separate-users`, and is
  restarted when the login changes or is withdrawn.
- When a login is withdrawn or replaced, or the agent is removed from the
  machine, the controller removes the login's files from the agent's state and
  its token from the agent's configuration; an agent host that starts with no
  login removes any left. A failure to remove one is logged as an error. An
  OpenCode console login lives in OpenCode's own database, so that database
  goes with it, and with it the agent's OpenCode sessions.
- Checking a given login writes it to `login-check/<provider>` in the data
  directory; that copy is removed as soon as the check is done.
- Claude and Antigravity can also be given a Vertex AI login: a Google Cloud project, a region,
  and a Google credential, either a service account key (recommended: one for a
  service account that can use only Vertex AI, `roles/aiplatform.user`) or the
  owner's own `gcloud auth application-default login` sign-in, which carries
  all of their Google Cloud access. The agent host writes the credential to
  `provider-home/google-credentials.json` in its own state (mode 0600), and the
  agent's environment gets `CLAUDE_CODE_USE_VERTEX=1`,
  `ANTHROPIC_VERTEX_PROJECT_ID`, `CLOUD_ML_REGION` and
  `GOOGLE_APPLICATION_CREDENTIALS` pointing at that file, with
  `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` blanked. Antigravity (Google's
  `agy` CLI only, not the retired `antigravity-acp`) gets `AGY_ADC_AUTH=true`,
  `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_QUOTA_PROJECT` (the project),
  `GOOGLE_CLOUD_LOCATION` (the region) and the same
  `GOOGLE_APPLICATION_CREDENTIALS`, with `GEMINI_API_KEY` blanked. Its copy of
  the credential names the login's project as `quota_project_id`, which agy
  bills over `GOOGLE_CLOUD_QUOTA_PROJECT`, and its login is taken only at
  location `global`, `us` or `eu`, where Google serves agy's models. Each agy
  process also gets `BAICODE_MANAGEMENT_ENDPOINT_URL`, pointing at a loopback
  relay in the agent host that passes agy's Business AI Code calls to Google
  unchanged, but answers Google's refusal to bill the model catalog to a
  project the account may not use (`USER_PROJECT_DENIED`) as the service
  being turned off, so agy 1.5.30 and later run on their built-in model list
  rather than none (`agent-providers/src/antigravity/model-catalog-relay.ts`).
  The relay reaches Google through the proxy agy is set to use
  (`HTTPS_PROXY`). Node before 22.21 (or 24.5 on Node 24) cannot, so there
  agy behind a proxy runs without the relay, and the host log says so.
- Claude can also be given an Amazon Bedrock login, on a server with the
  `additional_agent_providers` flag on: a Bedrock API key, the AWS region it
  was made in, and optionally a model (a Bedrock model or inference profile
  id). The agent's environment gets `CLAUDE_CODE_USE_BEDROCK=1`,
  `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION`, here as on a person's own
  computer in Console. On a Switch Cloud box the provider gateway holds the
  key instead (see `src/box/BOX-MODE.md`).
- On a Switch Cloud box, a model login can also be given to the box once, for
  every provider there that can use it (box model logins, in
  `src/box/BOX-MODE.md`).
- Logins are kept in memory only, and fetched again every ten minutes and on
  each `provider.login` and `provider.recheck`. When Switch cannot be reached,
  the login already held is kept.
- A controller whose credential is handed over (`--credential-stdin`) keeps no
  key across starts unless its parent hands one over with it (`--sealing-key-stdin`), so without one
  it registers none and uses only the machine's own logins.

#### Signing a provider in through a browser

The owner can also have the machine sign Claude Code, Codex, OpenCode, Cursor
or Antigravity in itself, from Switch's web dashboard ("Sign in with browser"),
with no login to paste. Switch
queues `provider.login` with `method: "browser"`, which runs beside the other
operations rather than holding them up:

- Claude Code: the controller runs `claude setup-token` under a terminal
  (`script`, util-linux on Linux and BSD on macOS; Windows is not supported),
  with a config folder of its own so nothing of the machine's changes. It
  reports the authorize link; the owner signs in on it and pastes back the code
  the page shows, which the controller types in. The CLI prints a long-lived
  token.
- Codex: the controller runs `codex login --device-auth` with a `CODEX_HOME` of
  its own, and reports the page and the one-time code to type there. Once the
  owner signs in, it reads the `auth.json` the CLI wrote and removes it.
- OpenCode: the controller runs `opencode auth login --pure --provider openai
  --method "ChatGPT Pro/Plus (headless)"` with XDG folders of its own: the same
  ChatGPT page and one-time code as Codex. It reads the `auth.json` the CLI
  wrote (it must hold a ChatGPT sign-in, as the CLI ends without an error
  when it saved none) and removes it.
- Cursor: the controller runs `agent login` (with `NO_OPEN_BROWSER`) and reports
  the page; the CLI notices the owner signed in there by itself. With the
  server's `grok_build` flag on, Grok Build, which Cursor became, runs `grok
  login --device-code`: an xAI page with its code, and the login kept in
  `~/.grok/auth.json`. The controller learns the flag from each status answer
  (`feature_flags`) and checks its providers again when it changes.
- Antigravity: the controller runs Google's `agy acp --login` and reports the
  Google page; the owner pastes back the code the page ends on (or its full
  address), which the controller types in as a line. The retired
  `antigravity-acp` wrapper is refused.

The login Claude Code, Codex or OpenCode ends with is sealed to the machine's
own key and kept by Switch as a login given to the machine, then taken up like
any other: it is used and withdrawn the same way, and outlives the controller.
Cursor and Antigravity keep the login inside their own CLI instead (the system
keychain on macOS; `~/.config/cursor/auth.json` and
`~/.gemini/antigravity-cli/antigravity-oauth-token` on a Linux machine without
one), and read a Google or Cursor sign-in from nowhere else: Cursor takes no
given login but an API key, and agy no token file. So their sign-in leaves the
machine signed in as if done there by hand, in the controller user's own
profile: Switch never holds it, it is not withdrawn from Switch (sign out on the
machine), and agents that run as users of their own (`--separate-users`) do not
see it. The controller then checks the provider and reports it. The controller
reports the page as the operation's progress every couple of seconds (which
renews its lease), never logs the login, and ends the sign-in, with the CLI,
after ten minutes, when the operation is cancelled (starting another for the
provider cancels it) and when it stops. A code Claude Code refuses fails the
sign-in at once with the CLI's words. A controller that keeps no key across
starts cannot keep the login, so it refuses.

In box mode (Switch Cloud) the providers in `BOX_BROWSER_SIGN_IN`
(`box/gateway-logins.ts`) sign in through a browser, each as its runtime's
`box` says: Claude Code's setup token and Codex's ChatGPT sign-in are kept as
above and go through the provider gateway like a pasted one, so the agents'
CLI never holds them (the gateway adds the beta flag Anthropic takes a setup
token with, `oauth-2025-04-20`, which Claude Code doesn't send for a token in
`ANTHROPIC_AUTH_TOKEN`); Cursor's, Antigravity's and Muse Code's login files are
put in the agents' home; and Copilot's device sign-in ends in its token, kept
as above and then handed to the agents' environment as a pasted Copilot token
is. The others are refused. `box/BOX-MODE.md` has the details.

### Agent secrets

A person's own secrets given to an agent are sealed to the same machine key, and
the controller reports `agent.secrets` whenever it keeps that key across starts.
Each session's agent host reads the agent's grants from Switch, and the
controller opens each one with its key, for its own id and the agent it runs,
never for ones Switch names. The key never leaves the controller's process:

- An agent host in the controller's process is handed the opener directly.
- An agent host that runs as a user of its own (`--separate-users`), or in a
  split box's agents container, asks the controller over its hub
  (`open_secret`, answered `secret`). The agent is the one the hub connection's
  signed upgrade names, never one the request does, and on a split box nothing
  is opened before the host's ticketed hello. The controller names itself in
  those hosts' credentials (`SWITCH_CONTROLLER_ID`), which is what turns the
  request on.
- An isolated agent run detached (desktop, an unsplit box) gets no secrets yet:
  its session says so.

Agents that share an OS user can read each other's delivered secrets: a grant
controls delivery, not isolation. Only `--separate-users` keeps one agent's
secrets from another's.

### The controller credential

`enroll --secret-store` says where the controller credential is kept, and the data
directory remembers it:

- `keychain`, the default on macOS: the login keychain, through `security`. The
  launchd agent runs in the user's session and can read it.
- `secret-service`: the desktop keyring on Linux (GNOME Keyring, KWallet), through
  `secret-tool`. Choose it only where the keyring is unlocked whenever the controller
  starts, which a service started at boot usually is not.
- `file`, the default on Linux: a file only the user can read, in the data directory.

### Updates

When Switch names a release for this controller, `run` follows it; otherwise
`update` does it by hand.

**The release Switch names.** A status response can carry
`controller_release: {"version", "url", "sha256"}`. When it names a version newer
than the one running, the controller:

1. waits until no session on the machine is in the middle of a turn, checking at
   each status report and every few seconds while it waits, and reports
   `update: {"target", "state": "waiting_idle"}` in its status meanwhile. Each
   agent host reports which of its sessions are busy; one that has not said yet
   counts as busy. Idle sessions do not hold the update back: those in the
   controller's own process are restarted with it and resume their
   conversations, and agents running in a process of their own keep running
   through it (once the controller is back on the new release, it restarts each
   of those onto it as soon as none of its sessions is mid-turn: each records
   the shared-host bundle it runs in its `health.json`). An agent host too old to report busy sessions holds it back
   while it has any session, as `sessions_running` counts them;
2. downloads the package over https (an `http` URL is refused) into
   `<data dir>/updates/` (at most 200 MB), checks its SHA-256 against the one
   Switch gave, then fetches `<url>.sig` and checks the release signature for that
   version and SHA-256 against the keys built into the controller (see
   [Release signing](#release-signing)); a package that fails either check, or has
   no signature, is deleted and the attempt reported as failed. The server alone
   cannot make a controller install a package: only one the release workflows
   signed;
3. installs it from that file, never from the URL, with `npm install
   --ignore-scripts` (no install script runs), checks that the installed CLI
   says `--version` is that version, checks again that no turn started
   meanwhile, and switches to it;
4. exits with code `7`, and its service starts it again on the new release.

An older version is refused, reported as `update: {"target", "state": "failed",
"problem"}` and logged: old releases stay validly signed, so following Switch
back to one would let a server return every controller to a release with a
fixed vulnerability. Rolling back is done on the machine, by installing the
older release there.

**Release lines.** A version is on the stable line (`x.y.z`) or the development
line (`x.y.z-<prerelease>`, such as `0.33.4-dev.1002.ga99bd0c`). A controller
follows only a release on its own line. Development builds made after a stable
release are numbered below it (`0.33.4-dev.N` ranks below `0.33.4`), so
crossing the line by version order would install older code, which may not
even start. Switch names a release on the other line to no controller, and the
device page says "Different release line" with both versions. A controller
that is named one anyway (by a server from before this rule) refuses it and
reports `update: {"target", "state": "failed", "problem"}` saying why. To move
a machine to the other line, install a release from it there yourself: run
`install.sh` again for the newest stable release, or, for a host Switch Console
set up, remove the host under Settings → Remote hosts in Console, then add it
and set it up again, which installs the release the server names.

A failed attempt is reported (`update: {"target", "state": "failed", "problem"}`)
and logged, and the same release is not tried again for an hour, or for a day
when it was installed and did not start (see [The start guard](#the-start-guard)).
The last attempt is kept in the data directory, so a restart does not retry it
either. The attempt is the version and its SHA-256: a release named again with
another hash is a new attempt, tried at once.
Absent or null, `controller_release` leaves the controller alone; one that cannot
be read is logged and treated as absent. A controller Switch Console runs never
updates itself: its own (run with `--credential-stdin`) and one it starts on an
SSH host (run with `--updated-by-console`) update when Console replaces their
bundle. Each reports `controller.updated_by: "console"` in its status (`"self"`
otherwise), and Switch names it no release.

**Turning it off.** `SWITCH_CONTROLLER_SELF_UPDATE=off`, in the controller's
environment or in the `--env-file` it runs with (the one `install-service
--env-file` set up), or `run --no-self-update`, keeps the controller on the
release it has. When Switch names another, the controller installs nothing and
reports `update: {"target", "state": "failed", "problem"}` saying self-update is
off, as it does for any controller that cannot update itself. `on` (or unset) is
the default; any other value stops `run` with a configuration error. `update`
still installs by hand. The device page shows such a machine's update as
failed, with that reason. To turn it back on, remove the line (or set it to
`on`) and restart the service.

Where it installs depends on how the controller was installed:

- **As a service, of your user or with `--separate-users`:** into its releases
  directory, `<data dir>/releases` for a service of your user (`--releases-dir`,
  which `install-service` passes to `run`) or the one the separate-users setup
  names (see [Each agent as a Linux user of its own](#each-agent-as-a-linux-user-of-its-own)).
  Each release is `<releases>/<version>/`, an npm prefix: it installs into
  `<version>.partial`, checks it, renames it, then points `<releases>/current`, which
  the service runs through, at it in one step. It keeps the release it replaced and
  at most one older one, and never touches a prefix outside the directory, such as
  the npm install `current` first named. A failed install leaves `current` as it
  was. A service of your user installed before releases directories updates in
  place, as below, until `install-service` is run again.
- **A plain npm install, not run as a service:** with `npm install --global
  --ignore-scripts --prefix <prefix>`, over the prefix the running controller came from, as `update`
  does. A controller run from a checkout does not update itself, and reports why,
  as does one on Windows. Under systemd (which sets `INVOCATION_ID`) or launchd
  (`--launchd`) it exits `7` to be restarted; run any other way, it installs,
  reports `restart_needed` and logs that it must be restarted, and keeps running.

**By hand.** `update` installs the newest published release with npm and restarts
the service if it runs; `update --check` only says whether there is one. `run` logs
a warning when a newer release exists, and `doctor` shows it. `update` refuses to
install into a releases directory, which only its controller installs into. Run from
the npm install, it installs there and points the service's `current` back at it when
that is newer than what `current` names.

On a development build, `update` refuses and says so: it installs only stable
releases, which are older code than the build. `run` doesn't log that a stable
release is available on a development build either. Such a controller follows
the development build its Switch server names; to move it to a stable release,
install that release by hand and run `install-service` again.

### The start guard

A release can install cleanly and still not run: it may exit at once on an
argument its unit passes, crash in a loop, or never reach Switch. Without help
the machine then stays offline until someone repairs it there. So, under the
systemd user unit `install-service` wrote (on Linux, of your user; not with
`--separate-users`, launchd or a supervisor of your own, where the update goes
ahead as before), a controller arms a guard before it switches releases:

1. it snapshots its store beside `controller.db` and writes
   `pending-update.json` in its releases directory, naming the release it
   leaves and the one it moves to;
2. it writes, enables and starts a second unit, `<unit>-start-guard.service`,
   which runs `start-guard` from the release it leaves, by its own path, so
   the new release's code plays no part in its own rescue;
3. it points `current` at the new release and exits `7`.

The new release removes the marker when it first hears back from Switch. Until
then the guard checks the service every two seconds. It puts the previous
release back when the service fails (an exit code systemd doesn't restart,
such as `2`), restarts three times more than the hand-over itself, or the
marker is still there two minutes after the guard started. Being enabled, it
runs again after a reboot inside that window, with the full two minutes. To put
the release back it stops the service, points `current` at the previous
release, puts the snapshot back only when the new release changed the store's
format (the old files go to `<data dir>/store-before-revert-<attempt>/`, for a
person, and are removed at the next confirmed update), records the attempt,
starts the service and removes its own unit. The previous release then reports
the update as failed, with the reason ("0.33.4 was installed but did not start
(exit code 2)"), and the device page shows "Update failed" with it. The guard
logs to `journalctl --user -u <unit>-start-guard`.

A release that did not start is held back for a day. If the revert was a false
alarm (the release was fine, but Switch couldn't be reached for those two
minutes), any of these moves the machine on:

- wait: after the day, the same release is tried again by itself;
- have the server name another release, or the same version with another
  SHA-256: that is a new attempt, tried at once;
- reinstall the machine: run `install.sh` again, or, for a host Switch Console
  set up, remove it under Settings → Remote hosts in Console, then add it and
  set it up again.

A person who stops the service by hand during the window gets the previous
release back in `current`, and the service stays stopped. The guard does not
cover `update`, which replaces the npm install it runs from and keeps no
previous release, nor a first install, which has nothing to go back to.

### Installed by Switch Console on an SSH host

When its server names a release (`switchCore.controllerRelease` is set),
Switch Console sets an SSH host up with this controller, the server's exact
release, rather than with its own. Over SSH it runs Console's controller once
as a bootstrap: `install-release --prefix <base>/package-<version> --version
<v> --url <url> --sha256 <hex>` downloads and checks the release (its SHA-256
and signature, as the updater does) and installs it with no install scripts.
Then it runs `enroll` and `install-service` from that release. `<base>` is
`~/.local/state/switch/agent-controller/server-<server id>`, and the service is
`switch-agent-controller-<8 hex>`, named from the folder `enroll` placed the
controller in. From there it updates itself like any other, with the start
guard, and Console never replaces it. Console removes package folders that
`current` no longer names when it next connects.

Console falls back to installing its own controller, as before, when the
server names no release, the host isn't Linux, has no systemd user manager with
lingering, or no npm (beside `node` or on `PATH`), or the install fails. The
Agent controller card on the host's device page in Console says which runs and
why.

**Console's own controller instead.** When setting a host up, the consent step
offers "Use this Console's controller". Ticked, Console installs its own
controller as it always has (`--updated-by-console`, in
`~/.local/state/switch/agent-controller/console-<server id>`), replaces it when
Console updates, and the server names it no release. In a development build of
Console (`pnpm dev`, or an app built on a laptop or from a branch) it starts
ticked. There is no switch on an installed host: to change it, remove the host
under Settings → Remote hosts, then add it and set it up again with the box
ticked or not. That makes a new
device, so its agents are placed again.

**Testing a branch controller.** A server only names signed releases, which a
branch build isn't. To run a branch controller on an SSH host against a server,
run Console from the branch (`pnpm dev`) and set the host up with "Use this
Console's controller" ticked (the default there). Console carries the branch's
controller to the host and keeps it, and the server names it nothing. A dev
Console uses a profile of its own, so the device it sets up sits beside any
device the installed Console set up on that host, with its own folder, unit and
credentials. To try the release path itself with a branch build, pack it
(`pnpm --filter @switch-console/agent-controller run package`) and install it
on a test machine with `npm install --global --ignore-scripts <the .tgz>` and
`install-service`. From there it updates itself only to a newer release the
server names on its line, and never to a package the release workflows didn't
sign.

**Turning one off by hand.** Removing the host under Settings → Remote hosts
turns its controller off for you: Console revokes the
device, stops and removes the guard unit and then the service, and removes the
folder. When Console can't (a Console older than the standard install shows the
host as not set up, or the Console profile that set it up is gone), do it on
the host:

```bash
systemctl --user list-unit-files 'switch-agent-controller-*'    # find the unit
unit=switch-agent-controller-<8 hex>
systemctl --user disable --now "$unit-start-guard.service" "$unit.service"
rm -f ~/.config/systemd/user/"$unit-start-guard.service" ~/.config/systemd/user/"$unit.service"
systemctl --user daemon-reload && systemctl --user reset-failed
rm -rf ~/.local/state/switch/agent-controller/server-<server id>
```

Then remove the device from the Devices page in Switch, which revokes it. Run
the `rm -rf` only when no other controller of that server is left in the
folder. A Console older than the standard install that sets such a host up
again installs its own controller beside it, under `console-<server id>`, with
its own unit: the two share nothing. Back on a newer Console, the device page
lists that one as left over, with "Turn it off".

**Setting a host up again: Console takes its controller back.** Console keeps
its own record of each host it set up. When that record is lost (a damaged or
reset profile, say) the controller keeps running and its agents keep working,
but Console no longer knows it is its own: no Restart, and the device shows as a
standalone machine. Setting the host up again fixes that. Before enrolling,
Console reads what is already enrolled in its own folders on the host for that
server, `server-<server id>` and `console-<server id>`, with the controller's
own `status`. A controller there that Switch lists as yours on the Devices page,
that isn't revoked, and that runs or starts is taken back: Console writes its
record again and enrolls nothing, so it is the same device with the same agents.
A standard one keeps updating itself; Console's own is started again on this
Console's build, as a restart does. The Agent controller card then says "Took
back the controller already on this host".

A controller there that Console can't take back stops the setup rather than
adding a second device. When Switch answered that it isn't yours, Console says
to stop it, remove its folder on the host and its device, then set the host up
again; when Console couldn't check (Switch or the host couldn't be asked), it
says to stop it and set the host up again, which takes it back if it is yours.
The device the refused enrollment made is removed when Switch shows it never
connected. A revoked controller there is replaced by a new one, as before.

**A host whose controller Console didn't install.** A controller installed with
`install.sh`, or by another Switch Console (another profile, or one that's gone),
lives in a folder this Console doesn't use, so setting the host up adds a
second device beside it and its agents stay on the first. To end up with this
Console owning the host's controller:

1. Set the host up in this Console, which adds its own device.
2. Move each agent to it: "Change device" on the agent, in Console or the web
   dashboard. Chats and settings move; files in the agent's working folder
   don't.
3. On the host, stop and remove the other controller. For `install.sh`'s:
   `switch-agent-controller uninstall-service`, then its files in
   `~/.local/state/switch/agent-controller` (`controller.db*`, `secrets`,
   `releases`, `agents` and the like), keeping any `console-*` or `server-*`
   folder inside, which is a Console's. For another Console's:
   `systemctl --user disable --now switch-agent-controller-<its server id>.service`,
   remove that unit file, and remove its `console-<its server id>` folder.
4. Remove the other device on the Devices page, which revokes it.

If the other Console still runs, remove the host there first: it would
otherwise enroll its controller again once Switch no longer knows it.

### Release signing

Every published controller release carries, beside
`switch-agent-controller-<version>.tgz`, `switch-agent-controller-<version>.tgz.sig`:
an Ed25519 signature, base64 on one line, of the message

```
switch-agent-controller-release-v1
<version>
<the package's SHA-256, lowercase hex>
```

(each line ending in a newline, the last one included). It binds the version as
well as the bytes, so a signed package cannot be passed off as another version.
The trusted public keys are built into the controller (`src/release-keys.ts`, with
a copy in `install.sh` that a test keeps equal); a signature verifies when any of
them verifies it, which is how keys are rotated (see "Release signing" in
`RELEASING.md`). The controller (`run` and `update`) and `install.sh` refuse a
release with no signature, a signature that does not verify, or a non-https URL,
and install nothing at all while the list of trusted keys is empty.

### Checking a machine

`doctor` checks what a machine needs to run agents and says what to do where it
falls short: Node, the platform, enrollment, the credential, the server (exchanging
the credential, so a proxy that does not send `/v1` to switch-core shows up),
the shared-host bundle, each provider CLI on `PATH` and its sign-in, the service,
and updates. It exits 1 when a check fails.

### Running under your own supervisor

To run it under another supervisor, have it run `run` and restart it on exit code
`1` only. Do not restart it on `2`, because it would fail the same way until its
configuration is fixed, nor on `3`, because a revoked controller must be enrolled
again, nor on `4`, because two instances would take the stream from each other in
turn, nor on `5` or `6`, because the server has said it will refuse this controller
the same way again. Do restart it on `7`: it installed the release Switch names and
ends to run it. With systemd, `Restart=on-failure` and
`RestartPreventExitStatus=2 3 4 5 6`. A controller run outside systemd and launchd
installs the release Switch names without exiting; restart it to run it.

## Run by a parent process

Switch Console runs this controller as a child process for "Run managed agents on
this computer". It enrolls through its own signed-in session and keeps the
credential in its encrypted secrets store, so the controller is handed what
`enroll` would have written, without anything reaching the disk:

```bash
switch-agent-controller run \
  --data-dir <dir> \
  --controller-id <id> --server <agent-bridge-url> [--name <name>] \
  --credential-stdin \
  [--shared-host-bundle <path>]
```

- `--controller-id` and `--server` adopt an identity enrolled elsewhere. A data
  directory that holds no identity is seeded with it; one that holds the same
  identity is used as it is; one that holds another controller's is refused
  (exit code `2`), as `enroll` refuses it. `--name` (default: the host name) is
  recorded only when the identity is seeded.
- **A new server URL for the same controller.** When the data directory holds
  this controller (the same `--controller-id`) at another server URL, the
  stored server is replaced with the new `--server` and the controller runs
  against it, with a warning in the log naming both. The cached assignment and
  agent cursors are kept: they belong to the controller, not to the address it
  was reached at. This is how a parent follows its Switch server to a new
  address: it stops the controller and starts it again with the new
  `--server`. Only the server moves this way; a different controller id is
  still refused.
- `--credential-stdin` reads the controller credential from stdin, to the end of
  the pipe, and keeps it in memory only (the memory secret store). With
  `--sealing-key-stdin` it is JSON `{"credential", "sealingKey": {"publicKey",
  "privateKey"}}` from a parent that keeps the machine's sealing keypair
  (Console does), which the controller then uses and registers as its own. The parent
  writes it and closes the pipe; the controller gives up after 10 s, and refuses a
  terminal. Nothing is written to `secrets/`, and nothing goes into the
  environment, so the agent hosts and sessions the controller starts never inherit
  it. On revocation the controller forgets it, records the revocation in
  `controller.db` and exits with code `3`; the parent deletes its own copy.
- `--shared-host-bundle` (or `SWITCH_CONTROLLER_SHARED_HOST_BUNDLE`) names the
  agent-providers shared-host bundle. Without it the controller resolves the one
  built in the workspace, which a bundled controller does not have. `status`
  takes the same flag.

Under Console the controller runs on Electron's own binary with
`ELECTRON_RUN_AS_NODE=1`, as Console runs its local hosts. That variable stays in
the environment the controller passes to the shared host, so the agent hosts and
session hosts it launches with `process.execPath` run as Node too.

## How it works

- Exchanges its long-lived credential for a one-hour access token. It refreshes the
  token at 80% of its lifetime, and exchanges once more if a request is refused
  with a 401.

### The controller stream

- Opens a connection (`POST /v1/controllers/{id}/connection`) with each agent's
  cursor (the last sequence its agent host confirmed, or `"head"`), then attaches a
  WebSocket to it (`/v1/controllers/{id}/connection/ws`). It carries every bound agent's
  events (`agent.event`, `agent.gap`, `agent.session_command`,
  `agent.approval_outcome`), its attachment and room membership (`agent.attached`,
  `agent.detached`, `agent.rooms`), and the management nudges (`assignment.changed`,
  `operation.pending`, `credential.revoked`).
- Answers every `ping` Switch sends on the socket (each `heartbeat_interval_s`, 2 s)
  with a `pong` naming each agent's confirmed cursor: that pong is its heartbeat.
- The open and every beat also carry `placements`: for each agent whose running
  agent host has a session placed in a room, those rooms. It is the
  whole current map each time (Switch replaces what it held), and agents with no
  placement are left out, so a placement the agent host makes reaches Switch on the
  next beat.
- A dropped socket is reattached to the same connection. A connection Switch no
  longer knows (`unknown_connection`, `stale_generation`, or any `evicted` but
  `taken_over`) is opened afresh, from the cursors as they stand. Reconnects back
  off with jitter, except after close code 1012 (Switch restarting), which is
  retried within a second. A socket silent for 10 s (Switch pings every 2 s)
  counts as dropped.
- `taken_over`, as a frame or a refusal, means another instance of this controller
  opened the stream. This one stops its agents and exits with code `4`.
- Each agent's events are handed to its agent host one at a time, in order, and only
  the events that address the agent (the `addressed` filter Switch applies to a
  agent host). Events that arrive while its agent host is not running are held, up to
  5,000; past that the oldest are dropped and the agent host is told of the gap when
  it starts.
- An agent's cursor moves only once its agent host has taken an event. It is kept in
  `controller.db`, so a restarted controller resumes each agent where its agent host
  stopped.
- Placements say which room each session works in. An in-room command
  (`!reset`, `!compact`, `!interrupt`) arrives for a room and is handed to the
  session placed there.

### The local relay

- Listens on `127.0.0.1` only, on a port chosen once and reused while it is free.
  Each agent's `agents/<id>/credentials.json` names it as `SWITCH_API_ENDPOINT`,
  with a token minted for that agent (`swlr_…`) as `SWITCH_API_TOKEN`. A token the
  relay did not mint is refused with `401`; while the controller is still starting,
  with `503`.
- **The token never crosses the port.** Any local process can bind the port while
  the controller restarts, so the agent host signs each request instead
  (`Authorization: SwitchRelay-v1 agent=…,ts=…,nonce=…,mac=…`, an HMAC with a key
  derived from the token over the method, path, agent, time and nonce), and the
  relay answers with a proof over the nonce (`X-Switch-Relay-Proof`; on the hub, a
  `relay_proof` first frame). The agent host reads no answer, and sends no hub hello,
  without it, and keeps retrying. The relay takes each signature once, within a
  minute, and only if it was made after the relay began listening: one made while
  the port was free may have gone to whoever held it. If the clock steps back past
  when the relay began listening, the relay counts as listening from then, and logs
  it.
- **Refusals the relay can prove carry a proof too**, bound to their status and
  code (`X-Switch-Relay-Refusal`: `signature_invalid`, `signature_stale`,
  `signature_reused`, `agent_not_assigned`; on the hub, a `relay_refused` frame and
  close `4403`). The agent host takes one as final, except a stale or reused
  signature, which it signs again once. A refusal made without the agent's key (an
  agent the relay does not know, or `503` while it starts) carries none: the agent
  host treats it as it treats a squatter's answer, logs it as an error, and
  retries. An agent host that cannot connect at all only warns.
- **An agent host from before signing sends its relay token as a bearer.** The relay
  takes that only from an agent whose running host is on another shared-host bundle
  than the controller's (an outdated host, restarted onto the controller's bundle
  once none of its sessions is mid-turn), logs a warning for each such request,
  and answers it without a proof, as that host expects. Once the host runs the
  controller's bundle, or from any other agent, a bearer is refused with `401`
  (`relay_signature_required`). See `relay-auth.ts` in `switch-agent-runtime`.
- It serves no event stream and no connection bookkeeping of the agent protocol
  (`GET /agents/{id}/events`, `POST /agents/{id}/connection/…` answer `410`): the
  controller holds each agent's connection to Switch itself.
- **The hub**, at `ws://127.0.0.1:<port>/hub` with a signed upgrade, named in
  the credentials file as `SWITCH_AGENT_HUB`. An agent host in a process of its own
  hears its events there: the hub sends each event, gap, room control and approval
  outcome as a request, and counts it handled when the agent host answers `done`, as
  it does for an agent host in the controller's process. The agent host states its
  sessions' rooms there too (`placements`). One agent host per agent: a newer one
  takes the hub over (close `4409`, the older stands down). When the controller
  stops, the hub closes with `1012` and the agent hosts reconnect when it is back,
  resuming after the last event they handled.
- **Forwarded to Switch**, everything else under `/agents/{id}/…`,
  `/agent-sessions/…`, `/sessions/…`, `/version` and `/health`: operations, media,
  typing, history, session activity and approvals. The relay sends them with the
  controller's access token, `X-Switch-Agent-Id`, and `X-Switch-Room-Id`: the room
  the calling session is placed in (from `X-Switch-Session-Id`), or else the
  agent's only placed room. The agent host's connection id is not passed on.
  Bodies are streamed both ways; a request body up to 1 MiB is read first so it can
  be sent once more if Switch refuses an access token that went stale early.
  Switch's answer, refusals included, is passed back as it came.
- Nothing else is relayed. In particular the controller's own management and stream
  routes are never reachable with an agent's token, and an agent's token reaches
  only that agent's routes.

### Reconciling and reporting

- On every connect and every `assignment.changed`, it pulls the assignment with
  `If-None-Match` and reconciles. It also resyncs fully every 10 minutes.
- Reconciles each agent:
  - **Desired `running`, not yet applied:** writes the agent's relay credentials to
    `<data>/agents/<id>/credentials.json` (0600), prepares the working directory,
    writes the agent host root `<data>/agent hosts/<id>/` (`watch.json`, `config.json`),
    and starts the agent host in the controller's process.
  - **Desired `running`, at a newer revision:** the same, as a restart. The
    agent host is turned off and waited out, then launched again with the new
    template.
  - **Desired `running`, agent host gone with no recorded failure** (after a
    reboot, say): the agent host is launched again, once 15 s have passed since it
    was last launched, so an agent host still coming up is not launched twice.
  - **Desired `running`, relay credentials rewritten** (the relay came back on
    another port, or they were written before the hub): a running agent host is
    restarted so it reads them.
  - **Agent host failed or was taken over:** it is left down, and reported as
    `failed`. A new revision or an `agent.restart` brings it back. One that failed
    because the relay refused its token is relaunched once it has a new one.
  - **Desired `stopped`:** `watch.json` is set to `{enabled: false}`, and the
    agent host and its sessions are stopped.
  - **Removed from the assignment:** it is stopped, the relay stops accepting its
    token, and its credentials file and cursor are deleted.
  - **Revision older than the one already applied:** the controller refuses it
    (fencing).
- Status (`PUT .../status`) is sent on every observed change and at least every
  `report_within_s`, and never more than once a second. While the socket is
  attached, once a report taken `report_within_s` after it attached went out,
  the floor is `attached_report_within_s` from `connection_state` instead. It
  carries:
  - **Machine:** platform, disk, memory, sessions.
  - **Providers:** installed (a `PATH` lookup and `--version`), and login (the
    bundle's `--probe`, cached for 10 minutes).
  - **Agents:** each one read from its running agent host's state and
    `supervisor/failure.json`. `attached` means the agent's events are flowing on
    the controller stream (Switch attached it, and the stream is up) and its
    agent host is taking them.
- Operations:
  - `agent.restart` and `provider.recheck` run.
  - Every other kind is answered `failed` with `operation_unsupported`.
- On `credential.revoked`, or on any request refused as `controller_revoked`: it
  turns every agent off, stops accepting their tokens, deletes their credentials
  files and the controller credential, and exits with code `3`.
- On any refusal, or an `evicted` frame, saying `account_suspended` (the account
  the controller belongs to is suspended): it stops every agent by holding, and
  saving, its assignment with each agent stopped, so a restart starts nothing
  either. It keeps its credential and the agents' credentials files, does not
  exit, and asks Switch again every minute. Once Switch lets it in, the
  assignment it pulls starts the agents again.

## What it does not do

- No connector tokens and no sealed provider logins.
- An in-room command for a room with no session placed here, or arriving while the
  agent host is not connected, is dropped with a warning in the log. Switch keeps no
  copy to send again.
- Only enrollment by one-time code, or adoption of an identity a parent process
  enrolled (see "Run by a parent process"). There is no EC2 machine secret.
- No session limit is enforced. `sessions_max` is reported as `0`.
- OOM kills are not detected. `oom_kills` is always `0`.
- `restarts_10m` counts the relaunches reconciling made, not the restarts after a
  agent host failure.

## Where data lives

The data directory is the first of these that is set:

1. `--data-dir`
2. `SWITCH_CONTROLLER_DATA_DIR`
3. the OS default:
   - macOS: `~/Library/Application Support/Switch/agent-controller`
   - Linux: `$XDG_STATE_HOME/switch/agent-controller`, or
     `~/.local/state/switch/agent-controller`

The directory is created with mode 0700, and tightened to 0700 if it already exists.
It holds:

| Path | What |
|---|---|
| `device-policy.json` | What this machine allows its agents beyond their definitions (see above). Never sent to Switch. |
| `controller.db` | SQLite: identity, cached assignment, per-agent applied revision and local failures, restart times, each agent's stream cursor, the relay's port, status seq. Everything except the identity can be rebuilt from the server. |
| `secrets/controller-credential` | The controller credential, with the `file` secret store (see below). Absent with a keychain store, or when the credential is handed over with `--credential-stdin`. |
| `agents/<id>/credentials.json` | Each agent's relay endpoint, relay token and hub, in the layout the shared host reads. No Switch credential. |
| `agent hosts/<id>/` | Each agent's agent host state root: `watch.json`, `config.json`, `health.json` (what `status` reads), its journal, and `supervisor/failure.json` once it has failed for good. |
| `updates/` | A release being downloaded to update to (deleted once installed or refused), and npm's cache. The last update attempt is kept in `controller.db`. |
| `releases/` | With `install-service`: the releases the controller installed for itself, each an npm prefix, and `current`, the link the service runs through. |

An agent whose definition names no directory works in
`~/.switch/agents/<server>/<name>/` (`~/.switch/workspaces/<server>/workspace-<workspace id>/<name>/`
for a controller that knows its workspace: see below), where `<server>` is the server's address
(`localhost-8000`, `switch.example.com`). The server fills this path in once the
controller reports `machine.workspaces_dir`. A missing directory under that folder
is made; any other must already exist. A directory in the data directory is
refused (`definition_invalid`), whether named directly or reached through a link,
because an agent working there could read the controller's credential and keys.
The one exception is its `workspaces` folder, where agents defined before the
default moved to `~/.switch/agents` were given their directories.

Sessions an agent host starts keep their state where the shared host puts it
(`~/.local/state/switch/sdk-sessions/`), as they do under Console, except under a
data directory named with `--data-dir` or `SWITCH_CONTROLLER_DATA_DIR`: there they
are kept in its `sdk-sessions/`, so a controller run apart shares no session state
with the user's. A controller Switch Console runs keeps the user's folder, where
Console reads its sessions, and so does a named data directory that ran agents
before this version, so its sessions are found again. `SWITCH_SDK_SESSIONS_DIR`
names the folder outright.

### Several workspaces on one machine

Each workspace's controller has a folder of its own in the data directory,
`workspace-controllers/<server>/workspace-<workspace id>/`, from the workspace
Switch says the code belonged to (a workspace's id is unique only on its
server); `--data-dir` and `SWITCH_CONTROLLER_DATA_DIR` name that data directory,
as the OS default does. Each controller is a device of its own in its workspace,
with its own service, keychain entries and relay; the machine is the same device
in every workspace, so enrolling one again takes over the controller it ran
there, in its folder.

A data directory from before holds its controller itself. It stays there, and
any further workspace's controller goes in a folder beside it. A server too
old to say the workspace gets `controller-<controller id>/` instead.

Without `--workspace`, the other commands act on the controller the data
directory holds itself, from before; else on the only one in its workspace
folders; with more than one, they list them and ask for `--workspace`. It takes
the workspace's id or name, ignoring case, optionally after its server
(`switch.example.com/Engineering`), and a value naming no controller, or more
than one, is refused rather than falling back. What the CLI prints and writes
into a service names a controller beyond doubt: `--data-dir <data dir>
--workspace <server>/<workspace id>`, or `--data-dir <its folder>` for a
controller that knows no workspace. `install.sh` and Switch Console's SSH hosts
follow the folder `enroll` chose.

An agent's working directory may not be in the data directory or any of its
folders, whichever controller runs it. An agent with no directory of its own
works in `~/.switch/workspaces/<server>/workspace-<workspace id>/<name>/` when its
controller knows its workspace, so agents of the same name in two workspaces
don't share one; the tree is apart from the one below, so an agent's name never
meets a workspace's folder. A controller enrolled before it knew its workspace keeps
`~/.switch/agents/<server>/<name>/`, and its agents keep their folders.

## The file secret store

With the `file` secret store (the default on Linux), the controller credential is a
plaintext file. The file has mode 0600 and sits in a 0700 directory, and the
controller logs a warning saying so every time it starts. Anyone who can read this user's files, or
a backup of them, can act as this controller until it is revoked. If the file is
ever readable by other users, the controller refuses to use it. In that case, revoke
the controller in Switch and enroll it again.

The agents' relay tokens are plaintext files too, because the shared host reads
them that way. They are worth much less: the relay accepts them only on the
loopback interface, only while this controller runs, and only for that agent's own
routes. They hold no Switch credential, and a restart of the controller that has to
change port replaces them.
