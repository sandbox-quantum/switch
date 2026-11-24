# Add an agent provider

This is how to add a new agent CLI to Switch. If the CLI speaks the
[Agent Client Protocol](https://agentclientprotocol.com) (ACP), you write a hooks
file and a plugin entry, register each of them with one line, and add one line to
core's provider table. You don't write an adapter. A CLI that doesn't speak ACP
needs its own adapter; see [Not ACP](#not-acp) at the end.

New to this? Read [Adding support for a new agent CLI](new-agent-cli.md) first:
it's the short version, step by step.

Paths below are relative to the repository root. `<id>` is the provider id
Switch stores, in lowercase (`cursor`, `antigravity`). Choose it once: agent
records and sessions keep it, so it can't be renamed later.

## What you touch

| # | File | What it is |
|---|---|---|
| 1 | `console/packages/agent-providers/src/<id>/<id>-acp.ts` | The ACP hooks: how to run the CLI and what makes it different from other ACP agents |
| 2 | `console/packages/agent-providers/src/providers/registry.ts` | One line: `acpProviderRuntime(<id>Acp)` in `PROVIDER_RUNTIMES` |
| 3 | `console/packages/plugins/src/agents/impl/<id>/index.ts` and `icon.ts` | The plugin: name, description, how to find and install the CLI, and its icon |
| 4 | `console/packages/plugins/src/agents/plugin-registry.ts` | One line: the plugin in the registration list |
| 5 | `core/switch_core/providers/registry.py` | One entry in the server's provider table: the id and a label |
| 6 | `console/packages/agent-providers/src/<id>/<id>.integration.test.ts` | The conformance suite, run against the real CLI |

That is all a provider needs to run on a person's own computer and on a
self-installed agent controller. Console's create-agent flow, the provider
settings, the agent controller's status report, the gateway's provider list and
the server's validation all read these registrations.

Everything Switch does for a provider beyond running it is opt-in, one field at
a time, on registrations 2 and 5 (see
[5. What Switch can do beyond running it](#5-what-switch-can-do-beyond-running-it)):

- giving a machine its login through Switch;
- sending another machine this computer's sign-in;
- signing it in through a browser on a machine nobody sits at;
- running it on Switch Cloud.

A provider that sets none of them gets none of them, and every surface says so
the same way. If a change outside these files and fields seems to be needed,
the registration is missing something. Say so in your PR rather than adding
another hardcoded provider list.

Registrations 2 and 4 must name the same providers. Console and the agent
controller refuse to start when they don't, and the error names the half that's
missing.

## 1. The ACP hooks

Copy `console/packages/agent-providers/src/cursor/cursor-adapter.ts` or
`src/antigravity/antigravity-adapter.ts` and trim it. The interface is
`AcpProviderHooks` in `src/acp/hooks.ts`, and every field is documented there.
A minimal provider looks like this:

```ts
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';

export const exampleAcp: AcpProviderHooks = {
  provider: 'example',
  label: 'Example CLI',
  defaultBinary: 'example',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env }) => ({ command: binaryPath, args: ['acp'], env }),
  loginCommand: 'example login',
};

export function createExampleAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(exampleAcp, options);
}
```

The generic adapter already handles the following, picking behaviour from what
the agent advertises. **Don't re-implement any of it in hooks:**

- the `initialize` handshake, and refusing to start when HTTP MCP servers are
  configured but neither the agent nor its `mcpCapabilities` hook declares
  `http`;
- session start, and resume through `session/load` or `session/resume`. When the
  agent advertises neither, the host starts a fresh conversation and keeps the
  transcript;
- the session's MCP servers, both stdio and HTTP;
- prompts, attachments (images, audio and embedded resources where advertised,
  resource links otherwise) and the system context;
- streaming text and tool calls into the transcript, including diffs and raw
  output;
- permission requests:
  - allow once without asking for tools on the session's own MCP servers,
    everything in full access, and edits in auto-accept-edits;
  - otherwise offer allow once, allow for this session, and reject, and never
    offer permanent policies;
  - describe and decide a request that names only its tool call's id by the
    call the agent announced: its title, and whether it runs a command or edits;
- model selection through a `model` config option or through the session's
  `models` list;
- cancel, queued turns, process exit and errors.

Add hooks only for what really differs:

| Hook | When you need it |
|---|---|
| `launch` (required) | The binary, its arguments and its environment. It may prepare the host first, as Antigravity does with its profile directory. The environment is complete and not merged with anything, so add to `env`, never to `process.env`. It is told the session's runtime mode, for an agent whose permission policy is set at launch (DeepSeek Harness). |
| `loginCommand` (required) | The command a person runs on the execution machine to sign in. It is shown whenever the CLI is signed out. |
| `deviceLoginCommand` | A sign-in that needs no terminal: it prints a page and a one-time code, waits, and exits once the person signed in (Copilot's `copilot login --device-code`, Kiro's `kiro-cli login --use-device-flow`). Console runs it in place of `loginCommand`. `deviceLoginCommandFor` picks it by the executable found, where that matters (Grok Build's `grok`). |
| `terminalLogin` | `loginCommand` is a terminal app (a wizard, an account screen: a bare `qwen`, `droid`, `junie`, `goose configure`, `vibe-acp --setup`) that cannot run without a terminal. Console then does not run it: it offers the device flow, or the key form, and says to run the command in a terminal. |
| `checkSignIn` | Answers "is this CLI signed in?" **without signing it in**, or `unconfirmed` for a login it can't read. Use the `handshake()` it's given (and `request()` for a read-only call over the same connection, as Mistral Vibe does with `_auth/status`), the `connection()` that opened for anything more (Junie reads the account an empty session reports), or the CLI's own status command. Without it, the check runs the handshake and reports the sign-in as unknown. |
| `verifySignIn` | One small real request with the login `checkSignIn` found, for a CLI whose check can't tell whether it works (see Sign-in checks). Run only when a login is given or rechecked. |
| `mcpServersAtLaunch` | The agent ignores the MCP servers sent in `session/new` and reads its own configuration instead (Cline). `launch` is given the session's servers in `mcpServers` and writes them where the agent reads them, returning a `cleanup` that removes what it wrote; `session/new` is then sent an empty list. |
| `agentEnvironment` | Variables naming folders under the agent's own state root, for something the CLI otherwise keeps once per machine that one agent must not see of another. Qwen Code's saved memory is the example: `QWEN_CODE_MEMORY_BASE_DIR` goes to `<root>/provider-memory`. The agent controller and Console put these in every agent's configuration (`providerAgentEnvironment`). |
| `inheritEnv` | Environment variables the CLI reads, such as its API key, that the session host should pass through from the machine. The common vendor keys (`OPENAI_API_KEY`, `GEMINI_API_KEY`, proxies…) are already passed through. |
| `authMethodId` | The `authenticate` method to send when a session starts, given its environment and the method ids the agent's `initialize` lists; return undefined when that environment already signs the CLI in (Cursor with `CURSOR_API_KEY`), or the agent picks its own (Grok Build). Omit it for an agent that needs none. |
| `sessionMode` | The ACP mode for each Switch runtime mode, when the agent's modes are permission levels. |
| `sessionConfigOptions` | The session config options to set for each Switch runtime mode, when the agent's permission level is a config option rather than a mode (Junie's brave mode). Given the options the new session offers; a value the option doesn't offer fails the start. |
| `persistentPermissionKinds` | Permission option kinds the agent remembers beyond the session (Junie's `allow_always` writes its allowlist for every later run). They are never offered. |
| `promptCapabilities` | Content the agent accepts without advertising it. Prefer fixing the advertisement upstream. |
| `mcpCapabilities` | MCP transports the agent accepts without advertising them, such as HTTP for Mistral Vibe. Prefer fixing the advertisement upstream. |
| `mcpServerOf` | How a tool call names its MCP server, if the agent says so (in `_meta`, `rawInput`…), as one of the registered server names it is given. Without it, tools on registered servers still ask for permission. |
| `itemType` | Vendor typing for tool calls, such as subagents. |
| `toolTitle` | A title for tool calls the agent titles only with the tool's name (DeepSeek Harness): the command, the file. |
| `toolKind` | The ACP `kind` of a tool the agent leaves unlabelled (Cline reports `apply_patch` as `other`). It decides the approval a call needs, such as whether `auto-accept-edits` lets it through, and the card it shows as. |
| `permission` | A permission request the vendor uses for something else, such as Antigravity's questions. |
| `extensions` | Vendor-specific requests and notifications, such as Cursor's `cursor/ask_question`, `cursor/create_plan` and `update_todos`. Use `askQuestions`, `requestDecision` and `completeItem` on the context they're given; these already cancel when no turn is running. |
| `clientCapabilities` | Client capabilities to announce in `initialize` beyond the protocol's own, for requests your `extensions` answer. An agent that asks its questions as ACP form elicitations needs only `FORM_ELICITATION_CAPABILITIES` here and `answerFormElicitations` as `extensions`, both from `src/acp/elicitation.ts`, as Antigravity and Mistral Vibe use them. |
| `nativeSessionIdPrefix` | Only when an earlier, non-ACP runtime of the same provider stored session ids that must not be resumed. |
| `conversationMissing` | How the agent says it has no conversation to resume (OpenCode answers `session/load` with "session not found"). The session then starts a fresh conversation instead of failing to start. |
| `stopWaitsForCancelMs` | How long stopping a session waits, after cancelling its running turn, for the turn to end before the process is stopped. For an agent whose turns run in a daemon that outlives the process (Hermes' gateway), which otherwise loses the cancel and runs the turn on. |
| `steerMethod` | The vendor request that adds a message to the running turn (OpenCode's `_session/steering`). Set `capabilities.steering` with it. A message that changes the model, or would pass messages already waiting, is queued instead. |
| `compaction` | The prompt that compacts the conversation and how a session update reports its progress, for an agent Switch can compact (OpenCode's `/compact`). |
| `thoughtTokensSeparate` | The agent's `outputTokens` leaves out its `thoughtTokens`, so a turn's usage adds them (OpenCode). |
| `modelOptionAliases` | Model option keys an earlier release saved, mapped to the config option that now takes their value (OpenCode 1's `variant` is OpenCode 2's `effort`). A saved option the agent does not offer fails the turn. |

Then add the runtime to `PROVIDER_RUNTIMES` in `src/providers/registry.ts`:

```ts
acpProviderRuntime(exampleAcp),
```

### Sign-in checks

A sign-in check must never be what changes its answer. Don't call
`authenticate` from it: for most agents that's the sign-in itself, and it can
open a browser on the machine. The check runs whenever Console or the agent
controller asks about the provider, including on remote and headless machines.

The check spends nothing, so it often can't tell whether a login works: a key
in the environment is taken as given, and a login kept in the OS keychain
can't be read at all. Report the second as `unconfirmed`, never as signed in.
Where a login can be tried, add `verifySignIn`: one small real request (a
one-word prompt, or a free status call such as `droid doctor` with its
connectivity checks), parsed from the CLI's machine-readable output. The
agent controller runs it only when a login is given or rechecked, never on its
periodic check, and keeps its verdict until the CLI's own check says something
different. (Claude Code's runtime alone also sets `verifyOnStart`, so its login
is tried once on the controller's first check after it starts; leave it off for
a new provider.) Return null when there is nothing to try. Test each parser against
output captured from the CLI's tested version, in
`agent-providers/src/testing/fixtures/sign-in/` and `sign-in-fixtures.test.ts`.

### Subscription usage

Set the optional `readSubscriptionUsage` hook when the provider's local CLI can
report subscription quotas without an interactive sign-in or a model turn.
Console discovers the hook from the runtime and invokes it when the local usage
bar is enabled. Honor its abort signal and return sanitized results. A
workspace account fingerprint lets Console retain a previous reading on a
temporary error when the current account still matches.

Antigravity's reader requires `agy` 1.5.13 or newer. The `/usage` report was
verified on Windows with 1.5.13. Console checks sign-in first and disables usage
reads for a binary that reports model or conversation activity.

## 2. The plugin

The plugin is what Console shows and how it finds the CLI. Copy
`console/packages/plugins/src/agents/impl/cursor/` and edit it:

- `metadata` sets the display name, a one-line description and the docs URL.
  Optional fields, all documented in
  `console/packages/core/src/agents/plugins/index.ts`:
  - `cliLabel`: for when the name alone is ambiguous ("Cursor CLI").
  - `shortName`: the bare product name when the display name carries the
    vendor ("Codex" for "OpenAI Codex"); it prefixes suggested agent names.
  - `knownAgentType`: defaults to the id.
  - `sessionStartMaySignIn`: set it when starting a session can open a sign-in
    browser, so model listing checks sign-in first.
- `hostDependency` gives the executable names to look for on `PATH`, plus
  install commands per platform.
- `mcp`, `prompt`, `sessions` and the rest: for an ACP CLI that runs only
  through the session host, copy Antigravity's (`mcp: { kind: 'none' }`,
  `prompt: { kind: 'none' }`, and a `buildCommand` that throws).
- `icon.ts` holds an SVG. Give it an `alt`, and set `invertInDark` if it is a
  dark single-colour mark.

The plugin declares no advanced-configuration fields. Those are defined only in
core's provider table (step 3), and Console builds every agent's form from what
the agent's Switch server serves. A plugin only applies values: if the provider
takes settings, its plugin lists the keys it applies and the shape of each
(`mcp.launchProfileSettings()`, or `repoAgents.advancedSettings()` for a
provider that runs named definitions) and turns them into launch inputs. Leave
both out for a provider with no settings. A field the server defines that the
plugin doesn't apply is shown as one this Console can't apply, and the agent
controller refuses a definition that sets it.

Add it to the list in `plugin-registry.ts`. The list order is the order the UI
shows.

## 3. Core's provider table

Add one entry to the provider table in `core/switch_core/providers/registry.py`
with the id and a display label. Leave everything else at its default unless the
server really needs it:

- **Advanced settings:** none by default. Empty is valid, and Console then
  offers no advanced form. When the provider does take settings, this is the
  only place their fields (label, type, help, choices) are defined: add them to
  `core/switch_core/providers/advanced_fields.py`, and have the plugin apply
  each by its key (step 2).
- **Known-agent profile:** the generic managed-agent profile, keyed by the id.
- **What Switch can do beyond running it:** nothing by default. The logins it
  can be given, browser sign-in, Switch Cloud and this computer's sign-in are
  each a field, set with the runtime's matching field
  ([5](#5-what-switch-can-do-beyond-running-it)).
- **Auto mode:** offered, and on for a new agent, by default. Auto mode means
  the provider's own review lets safe actions run and asks before risky ones,
  so map Switch's `auto` runtime mode to that review in the hooks
  (`sessionMode` or `sessionConfigOptions`). Where the CLI's auto mode can
  run a risky command unasked, set `new_agent_auto_mode=False` (OpenCode,
  Droid, Copilot); where it has no review to turn on, set `supports_auto_mode=False`
  (Pi, Kiro, Cline). A provider with no review whose agents would otherwise
  ask before every action can start them with bypass on, everywhere
  (`new_agent_auto_approve`, Cursor) or only on a Switch Cloud machine
  (`new_agent_auto_approve_on_cloud`, Pi). Set the runtime to match:
  `acpProviderRuntime(<id>Acp, …, OPT_IN_AUTO_MODE)` or `NO_AUTO_MODE`, and
  the provider's four auto mode values in `support.json`, which holds the two
  to each other.

The server validates agent definitions, the gateway's provider list and
`get_advanced_config` from this table, and no migration is needed.

## 4. Conformance and the real CLI

Add `src/<id>/<id>.integration.test.ts`:

```ts
import { spawnSync } from 'node:child_process';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createExampleAdapter } from './example-acp';

describeConformance('example', {
  createAdapter: async () => createExampleAdapter(),
  unavailableReason: async () => {
    const probe = spawnSync('example', ['--version'], { encoding: 'utf8' });
    return probe.error || probe.status !== 0 ? 'the example binary is not on PATH' : null;
  },
  mcpServers: { echo: echoMcpServerSpec() },
});
```

The suite runs ten scenarios against the real CLI:

- a simple turn
- a file write in full access
- an approval accepted
- an approval declined
- an interrupt
- a message mid-turn
- resume
- a question
- a subagent
- a registered MCP server

It spends real tokens and skips itself, saying why, when the binary or sign-in
is missing. It doesn't run in CI, so run it locally with the CLI installed and
signed in:

```bash
cd console/packages/agent-providers
pnpm exec vitest run src/<id>/<id>.integration.test.ts
```

The suite gives the CLI a minimal environment (PATH, HOME and a few basics),
not your shell's. A CLI that signs in with an API key needs the key passed
through in `env`, or it falls back to its interactive sign-in and times out.
Cursor's test does this:

```ts
...(process.env.CURSOR_API_KEY ? { env: { CURSOR_API_KEY: process.env.CURSOR_API_KEY } } : {}),
```

Skip a scenario only when the CLI really can't do it, and give the reason in
`skip`, with the CLI version and date. Record the result in the known-limits table in
`console/packages/agent-providers/README.md`.

## 5. What Switch can do beyond running it

Each capability below is a field on Console's runtime registry
(`console/packages/agent-providers/src/providers/registry.ts`, whose types and
GA values are in `src/providers/support.ts`) and the matching field on core's
provider table (`core/switch_core/providers/registry.py`). A new provider
starts with none of them: `acpProviderRuntime(<id>Acp)` uses `NO_SUPPORT`,
and core's fields default to empty.

| Capability | Console runtime (`ProviderSupport`) | Core (`AgentProvider`) |
|---|---|---|
| Logins Switch can give a machine | `loginKinds`, `loginEnvironment` | `login_kinds` |
| A model provider's key (`model-key`) | `modelKey` | `model_key=ModelKeySupport(…)` |
| This computer's sign-in | `localSignIn` | `local_sign_in` |
| Browser sign-in on a machine nobody sits at | `browserSignIn: { account }` | `browser_sign_in=BrowserSignIn(account=…)` |
| Switch Cloud | `box: { login, browserSignIn, loginKinds, signInProxyHost }` | `cloud=CloudSupport(login=…, browser_sign_in=…, login_kinds=…, egress_hosts=…)` |

The two halves must agree:

- `console/packages/agent-providers/src/providers/support.json` holds every
  provider's values, in the shape the server serves them. Update it with the
  two registries.
- `support.test.ts` holds Console's runtime registry to that file, and
  `core/tests/switch_core/providers/test_provider_support.py` holds core's table
  to it. Change one side alone and one of the two fails.

Nothing else lists providers for these. Each surface reads the fields:

- core's management service: `browser_sign_in_offered` and `kept_on_box`;
- the providers list the gateway serves, which the web reads;
- the agent host's login schema, and the agent controller's box lists;
- Console's provider catalogue, which its interface reads (`providerSupport`).

Where a capability needs code as well as data, that code sits beside the
feature, and a test holds it to the field. Those places are named below.

Pass a runtime's support as the second argument of `acpProviderRuntime`, or
spread it into a runtime written out in full:

```ts
acpProviderRuntime(exampleAcp, EXAMPLE_SUPPORT),
```

Put `EXAMPLE_SUPPORT` in `support.ts` beside the GA five's.

### Sign-in from Console on this computer

Console runs the provider's sign-in itself
(`apps/switch-console-desktop/src/main/core/providers/provider-login.ts`): its
`deviceLoginCommand` where it has one, else its `loginCommand`
(`consoleLoginCommandOf`). It pipes stdin and stdout, with no terminal, and
relays each line it prints to the Sign in card in Meet switch-buddy, with a
button for each page it prints and the one-time code it reads (`deviceCodeIn`
in `plugins/src/provider-login/output.ts`). The person can paste a code back.
Every card keeps "Or run `<loginCommand>` in a terminal" as the fallback,
except where the runtime's `loginCommand` is null: Switch offers no sign-in
command there, and no card, hint or room message names one. Pi is the only
such provider. Its own sign-in, `/login` inside a bare `pi`, offers a Claude
Pro or Max subscription, which Anthropic does not allow through a third-party
tool, so Pi signs in only with a key it is given (`model-key`) or with AWS
credentials or a Bedrock API key in its environment. Core's `sign_in_command`
is `None` for it to match.

This works for a command that prints a link or a device code and exits:
`claude auth login`, `codex login`, `agent login`, `copilot login
--device-code`. It cannot work for a terminal app. Mark such a provider
`terminalLogin: true`, and give it a way in without one:

- a device flow (`deviceLoginCommand`), where the CLI has one; or
- a key it is given (`loginKinds` with `api-key` or `model-key`, below). The
  key form on the card in Meet switch-buddy and in Settings → AI providers
  gives this computer's own agent controller the login, sealed to its key as
  Give login seals one to any machine, and its sessions get it in the
  variables the CLI reads (`loginEnvironment`). Nothing is written to the
  CLI's own files. Console keeps this computer's sealing keypair in its
  encrypted secrets store and hands it to the controller with its credential
  (`--sealing-key-stdin`).

`console-login.test.ts` in agent-providers lists the providers whose only
sign-in is a terminal app; each must take a key.

### Giving a machine a login (Give login)

The owner gives a remote or headless machine a login from the web
(AI providers → device → Give login) or from Console. The login is sealed to
that machine's key in the browser or in Console, and Switch only passes it on.

1. **Core:** set `login_kinds` to the kinds it takes, in the order the form
   offers them. A kind is one of `api-key`, `setup-token` (Claude only),
   `auth-json` (the CLI's own sign-in file), `vertex` (Claude and
   Antigravity only, through `vertex-login.ts`), `bedrock` (Claude only: a
   Bedrock API key, its region and an optional model, behind the
   `additional_agent_providers` flag) and `model-key` (a model provider's
   key, below).
2. **Console runtime:** set the same `loginKinds`, and a `loginEnvironment`
   that returns the variables a session needs to use the login. For an API key
   that is usually one variable:

   ```ts
   loginEnvironment: (_root, login) => ({ EXAMPLE_API_KEY: login.credential }),
   ```

   For a sign-in file, it returns the directory `materializeHostedProvider`
   writes the file into under `root`. The agent controller hands this
   environment to the agent's sessions (`providerLoginEnvironment`), and the
   agent host's login schema (`hostedCredentialSchema`) accepts a given login
   only for a provider with a `loginEnvironment`. `support.test.ts` holds the
   two together: kinds without an environment, or an environment without
   kinds, fails.
3. **The agent host:** `applyHostedProvider` and `materializeHostedProvider` in
   `src/host/hosted-provider.ts` name the variable each GA provider's key
   goes in, and the file each sign-in file is written to. Any other
   provider's `api-key` and every `model-key` login go where its
   `loginEnvironment` says, so an API key needs nothing there. A sign-in file
   still does: add where it is written. Every variable a `loginEnvironment`
   hands a key or a setting in must be in `GIVEN_LOGIN_VARIABLES`
   (`support.ts`), which the controller strips from an agent's saved
   configuration when the login is withdrawn; `support.test.ts` holds each
   provider to it.
4. **Wording (optional):** `loginHint` in
   `console/packages/chat-ui/src/model/provider-catalogue.ts` says what to
   paste. Its fallback is "Paste a <name> API key.", and "Pick the sign-in file
   <name> writes when you sign in." for a sign-in file. Add a line there only
   if the key comes from somewhere a person wouldn't guess.
5. **Signed-in check:** the controller rechecks the provider once the login is
   in place, through the provider's `checkSignIn`. Make sure the check sees the
   variable `loginEnvironment` sets. Where it can't tell whether a key works,
   add a `verifySignIn`, as Claude Code has.

#### A model provider's key (`model-key`)

For a CLI that signs in to a model provider rather than to an account of its
own (Goose, and the bring-your-own-key paths of Pi, Qwen Code, Junie, Cline
and DeepSeek Harness). The login is JSON, sealed like any other:

```json
{"v": 1, "provider": "anthropic", "key": "…", "model": "…", "baseUrl": "…", "region": "…"}
```

- `provider` is one of `MODEL_PROVIDERS` (`agent-providers/src/model-key-login.ts`;
  core's `ModelProvider`): `anthropic`, `openai`, `google` (the Gemini API),
  `openrouter`, `amazon-bedrock`, `xai`, `groq` and `vertex` (Vertex AI). A
  Claude subscription is never one. `xai`, `groq` and `vertex` are behind the
  `additional_agent_providers` flag.
- `model` is optional; `baseUrl` is only for `anthropic` and `openai` (a
  gateway, a proxy, an OpenAI-compatible server); `region` is required for
  `amazon-bedrock` and `vertex` and refused for the rest. For Bedrock, `key` is
  a Bedrock API key (the bearer token), never IAM access keys. A Vertex AI
  login has no `key`: it carries `project` and `serviceAccount` (a service
  account key's JSON) instead.
- A Bedrock login that names no model runs on its region's Claude inference
  profile, from `defaultModel` in
  `agent-providers/src/providers/default-models.ts`, for every CLI that takes
  one: `us.` and `eu.` in those regions, `jp.` in Tokyo, `au.` in Sydney and
  Melbourne, and `global.` everywhere else, the profiles Pi's and Cline's
  catalogues list (neither has `apac.` ones for current Claude models). Left
  to its own Bedrock default, a CLI can pick one a key made in another region
  is refused (Pi's is a `us.` profile). The forms say which model that is, and
  the box's login check tries the key on it.
- On Switch Cloud the box's provider gateway holds the key, and a CLI is
  offered only the model providers it can be pointed at the gateway for, with
  no `baseUrl`. Which those are, per CLI, and box model logins (one model
  login given to a box for every provider there): `agent-controller`'s
  `src/box/BOX-MODE.md`.

Set `modelKey` on the runtime (core: `model_key`) to say which model providers
the CLI takes, whether it needs the model (`required`), picks one itself
(`optional`) or takes it from the agent's own setting (`none`), and whether it
can be pointed at another endpoint (`baseUrl`). The agent host refuses a login
the CLI cannot use (`modelKeyRefusal`), and so do the forms. Then turn the
login into the CLI's variables in `loginEnvironment`, with `parseModelKeyLogin`,
as `GOOSE_SUPPORT` does (`GOOSE_PROVIDER`, `GOOSE_MODEL`, that provider's key).
Blank the variables of the model providers not chosen, so a key the sessions
inherit from the machine is not used instead. A CLI that takes its model
provider and model only from its own configuration, never from the
environment, gets the route in a variable of Switch's own, which its `launch`
(and its `verifySignIn`) turn into the overlay the CLI reads, rather than
Switch writing the person's files: DeepSeek Harness's `SWITCH_DSH_LOGIN_ROUTE`
becomes a `--patch` file (`agent-providers/src/deepseek-harness/login-route.ts`).
Add that variable to the runtime's `inheritEnv` and to `GIVEN_LOGIN_VARIABLES`.
Where a CLI reads the provider
and the key from variables of its own instead, set those over whatever the
machine has, as `CLINE_SUPPORT` does (`CLINE_PROVIDER`, `CLINE_MODEL` and
`CLINE_API_KEY`). A CLI that may quietly run on another model than the one
the login names (Cline does, for a model it does not list) should say so from
its `verifySignIn`.

The web form and Console's form then offer the kinds. A device row whose
provider is installed and signed out shows "Give login". Once the machine
takes the login, the row reads "Given through Switch".

### This computer's sign-in

"This computer's sign-in" sends the login the CLI already has on the
computer Console runs on, as an `auth-json` login. Set `localSignIn` (core:
`local_sign_in`), which needs `auth-json` among the login kinds. Then add where
the CLI keeps its sign-in file to `localProviderAuthPath` in
`apps/switch-console-desktop/src/main/core/switch-servers/local-provider-sign-in.ts`.
A test there holds every provider with `localSignIn` to a path, and every
other provider to none.

### Browser sign-in on a machine nobody sits at

The agent controller runs the CLI's own sign-in on the machine, and relays
the page and the code to the person in the web or in Console. It keeps the
login the sign-in ends with as a login given to it.

1. Set `browserSignIn: { account: '<whose account>' }` on the runtime, and
   `browser_sign_in=BrowserSignIn(account=…)` in core. The account is what the
   forms say the person signs in with: "Sign in with your ChatGPT account".
2. Teach `startBrowserSignIn` in
   `console/packages/plugins/src/provider-login/browser-sign-in.ts` the
   command to run, how it shows its page (a link, or a link and a device code),
   and the login it ends with: a token it prints, or the file it writes. Add
   the provider to `BROWSER_SIGN_IN_PROVIDERS` there.
   `agent-controller/src/box/box-support.test.ts` holds that list to the
   runtimes with a `browserSignIn`.
3. **Wording (optional):** `BROWSER_HINTS` and `browserCodePrompt` in
   `chat-ui/src/model/provider-catalogue.ts` say what the page asks of the
   person.

The machine's controller must also report the `provider.login.browser`
feature. Every controller since browser sign-in shipped does.

### Switch Cloud

A Switch Cloud box runs only the providers with a `box` (core: `cloud`). Set
it once the provider is in the box image and its sign-in works there. All four
of these are needed:

1. **The image.** In `deploy/hosted/box/image/Dockerfile`, add a version
   `ARG` (and a checksum for a tarball), install the CLI under
   `/opt/switch/providers`, run its `--version` at build time, and turn its
   self-update off in the image's `ENV`. `agent-controller/src/box/box-support.test.ts`
   holds the `ARG` to the plugin's pinned version and the `ENV` to the
   runtime's `selfUpdateOffEnv`: add the provider's line there. Check its
   `--version` as the agents' user (uid 2000) with `HOME` set elsewhere than
   `/data/home`, as on a split box: a CLI that follows the home
   `/etc/passwd` names instead (Junie) needs its own state folder set.
2. **How it signs in on a box (`box.login`):**
   - `gateway`: the controller's provider gateway holds the login, and the
     agents' CLI gets only a base URL on the gateway and an opaque token. Only
     a provider whose API the gateway already forwards can be fronted
     (`agent-controller/src/box/provider-gateway.ts`). Add its plan to
     `gatewayPlanFor` in `box/gateway-logins.ts`, one per login kind in
     `box.loginKinds`. A `model-key` login needs no plan of its own when the
     CLI can be pointed at an endpoint (`modelKey.baseUrl`): set
     `box.modelProviders` to the model providers the gateway fronts
     (Anthropic, OpenAI), and the gateway hands the CLI what its own
     `loginEnvironment` makes of the gateway as the endpoint and the agent's
     token as the key, as for Goose, Qwen Code and Pi. Check first that the CLI
     really calls that endpoint: Pi reads none from its environment, so its
     `loginEnvironment` names one for the Switch extension its sessions load,
     which registers it as the provider's base URL. A test in `gateway-logins.test.ts` holds each of those
     kinds to a plan, and every provider that is not `gateway` to none. Add
     words for a login the box can't use, and for a key the provider refused,
     to `unusableLoginMessage` and `loginRejected` in
     `agent-controller/src/status.ts`, where the generic ones don't fit.
   - `kept`: the gateway can't front the CLI's API, so its agents hold the
     login themselves, where they could read it. That risk is accepted
     because a box is one person's and the login is that person's own. It
     takes one of two forms, or both:
     - **A given key** (Copilot, Droid, Cline, Junie): set `box.loginKinds`
       to the kinds a box takes, only the person's own key (never a
       subscription or a shared login), and nothing else is needed. The box
       hands the key to the agents' environment through the runtime's
       `loginEnvironment` (`keptLoginEnvironment` in
       `agent-controller/src/box/kept-logins.ts`), and lets it into a split
       box's agents container only in the variables that function sets
       (`keptLoginVariables`). Removing it withdraws it like any given login.
       A credential that can take another shape, whose secret goes in other
       variables (Junie's JetBrains service account), names that shape in
       the runtime's `loginVariableProbes`. A kind new on Switch Cloud for a
       provider every server offers (Cursor's API key) goes in the
       provider's `boxOnly` in agent-providers' `FLAGGED_LOGIN_KINDS` and
       chat-ui's (core: `cloud.flagged_login_kinds`), offered only with
       `additional_agent_providers` on; one new everywhere (Antigravity's
       Gemini API key) in its `everywhere` (core: `flagged_login_kinds`).
     - **A browser sign-in that ends in a given key** (Copilot's device
       sign-in): set `box.browserSignIn` and `box.browserSignInLogin` to the
       kind the sign-in ends in (core: `cloud.browser_sign_in_login`, chat-ui:
       `CLOUD_SIGN_IN_GIVES_LOGIN`). The controller seals it and it is kept
       as a given key, as above.
     - **A browser sign-in kept in files** (Cursor, Antigravity): name the
       files the sign-in writes in `KEPT_LOGIN_FILES`
       (`plugins/src/provider-login/browser-sign-in.ts`), and have
       `startBrowserSignIn` write them under its own home with
       `keepLoginFiles`. The controller refuses to start if a provider a box
       signs in that way has no files there. Removing the login signs the
       provider out on the box.
   - Both: a `kept` provider can still have login kinds the gateway fronts
     (Muse Code's Meta API key, Antigravity's Vertex AI login). Name each in
     `box.loginModes` (`{ vertex: 'gateway' }`, core: `login_modes`) and give
     it a plan in `gatewayPlanFor`, as for a `gateway` provider. The
     provider's own check runs first, so a sign-in kept on the box wins over a
     login the gateway fronts.
3. **What a box offers:** `box.browserSignIn`, and `box.loginKinds` for the
   logins a box may be given. For a `gateway` provider, those are only the
   kinds the gateway fronts. `box.signInProxyHost` is a host its browser
   sign-in reaches, which the box asks its egress proxy for before the sign-in
   starts.
4. **Egress.** Core's `cloud.egress_hosts` lists every host the CLI and its
   sign-in reach from a box, including `signInProxyHost`. Each must be on a part
   every box has in
   `deploy/hosted/controller/src/switch_hosted_controller/egress_lists.py`.
   That means `ai-providers` for a host only the gateway calls, or, for one
   the agents' CLI calls itself, `provider-clis` (a kept browser sign-in) or
   a `provider-<id>` part of its own (a kept key: add it to `PROVIDER_PARTS`
   there). A host only a flagged provider's browser sign-in reaches, which
   its agents never call (github.com for Copilot's device sign-in), goes in a
   part on a split box's controller login alone: add it to
   `CONTROLLER_PROVIDER_PARTS`. `test_provider_support.py` holds every
   provider's hosts to those parts. `box.signInProxyHost` is null for a provider a box doesn't sign in
   through a browser.

Hosted metrics still count box providers from their own list,
`PROVIDERS` in `core/switch_core/observability/hosted.py`. Add the provider
there too, or its counts land in `other`; `test_provider_support.py` fails
until it is.

### Onboarding: Get started and Meet switch-buddy

Onboarding reads the fields above. No onboarding code names a provider for
them:

- **The provider cards** (web Get started, and Console's cloud path in Meet
  switch-buddy) offer a provider's browser sign-in first, then the logins it
  can be given, with the account name from `browserSignIn`.
- **On Switch Cloud,** a provider with a `box` can be picked before the box
  has reported, because every box installs it. A provider without one shows
  "Coming soon" there once the box reports it missing.
- **On a device,** a provider that is installed and signed out, with nothing
  Switch can give it, reads "Sign in to it on <device> itself".
- **Order:** Claude Code and Codex are offered first in Meet switch-buddy
  (`PREFERRED` in `renderer/features/switch-buddy/buddy-providers.ts`). The
  web's "start with the provider already signed in" picks by recent use, then
  `OFFER_FIRST` in `gateway/src/pages/get-started/readyProvider.ts`. Both are
  preferences, not capabilities: a provider left out of them is offered after
  the ones they name.

### Checking it from the user's side

Walk each capability you set on a stack built from your branch, and put
screenshots in the PR:

- **Give login:** on the web, AI providers → a self-installed Linux device
  where the CLI is installed and signed out → Give login → paste a key. The row
  turns "Given through Switch", and a new agent on the device answers.
- **Browser sign-in:** AI providers → a headless device → Sign in with browser.
  The page opens, any code is pasted back, the row reads ready, and an agent
  answers.
- **Switch Cloud:** Get started → Switch Cloud → the provider → its login →
  switch-buddy answers on it. Then remove the login from AI providers.

## 6. Checks before you open the PR

```bash
cd console
pnpm -r --filter './packages/**' run build
pnpm -r run typecheck
pnpm -r run lint
pnpm -r run format:check
pnpm -r run test
```

If you changed core, also run `just check`, `just typecheck` and `just test`
from the repository root. Then open the pull request and fill in the template's
agent CLI section: the real-CLI test summary and a short video of the CLI
working in Console. [Adding support for a new agent CLI](new-agent-cli.md) says
what the video has to show.

## Not ACP

A CLI with its own protocol needs an adapter that implements `ProviderAdapter`
(`console/packages/agent-providers/src/adapter.ts`). Codex (JSON-RPC
app-server), OpenCode 1.x (HTTP and SSE), Pi (its RPC mode, with an extension of
Switch's own) and Claude (the Agent SDK) are the examples. OpenCode 2 is ACP, and
`opencode/runtime.ts` picks between the two by the installed version as each
session starts. Register it in
`PROVIDER_RUNTIMES` with its own `createAdapter`, `checkSignIn` and
`loginCommand`. Everything after step 1 is the same.
