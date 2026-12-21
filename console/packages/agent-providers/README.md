# @switch-console/agent-providers

Provider adapters that drive coding agents over their native SDKs and
protocols. These adapters are the only Console session runtime.

## Shape

- `src/adapter.ts` — the `ProviderAdapter` interface every provider implements.
  One adapter instance drives many sessions, keyed by Switch's session id.
- `src/events.ts` — the normalized `ProviderRuntimeEvent` stream. Orchestration,
  status derivation and the transcript UI consume only this; vendor payloads
  ride along in `raw` for debugging.
- `src/testing/` — the conformance suite (`describeConformance`) that every
  adapter runs against the real provider, plus `EventRecorder`.
- `src/acp/` — the generic Agent Client Protocol adapter every ACP-speaking
  CLI runs on, and the `AcpProviderHooks` a CLI supplies.
- `src/providers/registry.ts` — `PROVIDER_RUNTIMES`, the one list of providers
  the execution host can run: each entry's adapter, sign-in check and login
  command.
- `src/<provider>/` — one directory per provider. For an ACP CLI this is only
  its hooks.

## Transports (decided, do not relitigate per adapter)

Every provider here but `opencode`, `claude`, `codex`, `antigravity` and
`cursor` is experimental: a server offers it only with the
`additional_agent_providers` feature flag on.

On Switch Cloud a CLI that signs in with a model provider's key (Goose, Pi,
Qwen Code, Cline, Junie, and Claude Code for Bedrock) is offered only the model
providers it can be pointed at the box's provider gateway for, which holds the
key. The table of which those are, and box model logins, is in
`agent-controller`'s `src/box/BOX-MODE.md`.

| Provider | Transport | Why |
|---|---|---|
| `opencode` | `opencode serve` spawned per session, driven with `@opencode-ai/sdk` over HTTP + SSE | Sessions are server-side; permissions and questions are answerable over the API. One server per session because OpenCode stores MCP registrations per directory and Switch registers an MCP server per session. |
| `claude` | `@anthropic-ai/claude-agent-sdk` `query()` in streaming-input mode, one long-lived query per session | Mid-turn messages queue into the live loop; `canUseTool` carries both approvals and `AskUserQuestion`; sessions share the CLI's transcript files so `--resume` interoperates. |
| `codex` | `codex app-server` JSON-RPC over stdio | The Codex SDK wraps `codex exec`, which cannot answer approvals. app-server can, and supports `turn/steer`, `thread/resume` and `turn/interrupt`. |
| `antigravity` | `agy acp` (Google's Antigravity CLI), ACP over stdio, on the generic ACP adapter; a legacy `antigravity-acp` install still runs | Native sessions, resume, model selection, MCP registration, approvals, and questions as ACP form elicitations. Steering on `agy`: a message sent mid-turn goes as another `session/prompt`, and the turn ends with the answer to the latest one (agy answers the earlier prompt `end_turn` at once). The legacy runtime queues. |
| `cursor` | Cursor's `agent acp`, or with the server's `grok_build` flag on Grok Build (formerly Cursor): `grok agent stdio` too, ACP over stdio, on the generic ACP adapter | Native sessions, model catalogue, MCP registration and approvals, plus Cursor's question, plan, todo and task extensions. With the flag on, the id stays `cursor` so agents made before the rename keep running. `grok` is looked for first; `agent` may be Cursor's CLI or Grok Build under that name, told apart by the `authenticate` methods it lists (`cursor_login` for Cursor) and by what `about` answers. Grok Build is sent no `authenticate`: it signs in from its own login or `XAI_API_KEY`. |
| `deepseek-harness` | `dsh --profile acp`, ACP over stdio, on the generic ACP adapter | Persistent sessions resumed with `session/resume`, model routes through a `model` config option, MCP registration, cancel, and approvals through a dsh plugin Switch mounts on its `tools/pre-execute` gate. |
| `pi` | `pi --mode rpc`, Pi's own JSONL protocol over stdio, with a Switch extension loaded by `-e` for the session alone | Pi does not speak ACP, and `pi-acp` does not pass MCP servers on to Pi, while Pi itself never asks before a tool runs. The extension registers the session's MCP servers and asks the adapter about every tool call through an extension dialog, so the runtime mode is enforced in the adapter. It asks with the call's input as Pi gives it to the first `tool_call` handler: the user's own extensions load after it and may still change that input. If nothing in Pi connects the session's MCP servers (its built-in MCP support turned off or replaced), the session does not start. Nothing is written to Pi's own configuration. |
| `copilot` | `copilot --acp --stdio` (GitHub Copilot CLI), ACP over stdio, on the generic ACP adapter | Native sessions, resume, model selection, MCP registration (HTTP and SSE only) and approvals. Its modes (agent, plan, autopilot) are workflows, so none is set and the runtime mode decides each permission request. |
| `kiro` | `kiro-cli acp`, ACP over stdio, on the generic ACP adapter | Native sessions and `session/load`, model selection through a `model` config option, MCP registration, approvals, and questions asked as permission requests. |
| `mistral-vibe` | `vibe-acp`, ACP over stdio, on the generic ACP adapter | Native sessions, resume through `session/load`, model selection through a `model` config option, MCP registration, approvals, and questions as ACP form elicitations. |
| `goose` | `goose acp`, ACP over stdio, on the generic ACP adapter | Native sessions, resume, model selection, MCP registration and approvals. Every session is given a Goose mode, since a new one otherwise starts in the machine's `GOOSE_MODE`, which approves every tool call unless set. |
| `qwen` | `qwen --acp`, ACP over stdio, on the generic ACP adapter | Native sessions, model selection through a `model` config option, MCP registration, approvals and questions; hooks for its modes, sign-in check, tool metadata and question requests. |
| `droid` | `droid exec --output-format acp` (Factory Droid), ACP over stdio, on the generic ACP adapter | Native sessions, resume, MCP registration, and approvals; the runtime modes map to Droid's autonomy levels. |
| `cline` | `cline --acp`, ACP over stdio, on the generic ACP adapter | Native sessions, resume, model selection and approvals. Its ACP mode ignores the MCP servers sent in `session/new`, so they go in a per-session settings file named by `CLINE_MCP_SETTINGS_PATH` (`mcpServersAtLaunch`). |
| `junie` | `junie --acp=true`, ACP over stdio, on the generic ACP adapter | Native sessions, resume through `session/load`, model selection through a `model` config option, MCP registration and approvals; its brave mode is set from the runtime mode. |
| `hermes` | `hermes acp` (Nous Research's Hermes Agent), ACP over stdio, on the generic ACP adapter | Native sessions kept by Hermes' gateway daemon, resume through `session/load`, model selection through a `model` config option, MCP registration, and edit approvals through its modes. Its ACP toolset leaves out its question tool. |
| `muse` | `muse serve` (Meta's Muse Code), MSP v1 JSON-RPC over stdio | Native sessions, resume through `session/resume`, model and reasoning-effort selection (`model/list`, `session/setModel`, `session/setReasoningEffort`), per-session MCP registration (`sessionMcp`), approvals (`approval/request` + `approval/decide` with `:ask-me` for approval-required and `:auto-review` for auto mode), user input (`userInput/request` + `userInput/answer`), subagents, and compaction. |
| any new ACP CLI | ACP over stdio, on the generic ACP adapter | Write hooks, not an adapter: see [Add an agent provider](../../docs/add-an-agent-provider.md). |

## Rules for an adapter

- Map the vendor's permission model onto `RuntimeMode` inside the adapter.
  `full-access` must never surface a `request.opened` for ordinary work.
- Emit `turn.started` and exactly one `turn.completed` per turn id the caller
  passed in. A steered message reuses the running turn and reports it in
  `steeredInto`.
- Every `request.opened` and `user-input.requested` must be answerable through
  the adapter until the session stops; auto-resolve them with `cancel` on stop.
- Spawned processes get exactly `input.env`; do not merge `process.env`.
- Throw `ProviderSessionError` for a dead or unknown session, never return a
  boolean. Emit `session.exited` when the vendor process or server goes away.
- Log at warning for degraded-but-working, and emit `runtime.warning` so the
  UI can show it.

## Running the conformance suite

```bash
cd console/packages/agent-providers
pnpm test:integration                                   # all providers, sequential
pnpm exec vitest run src/opencode/opencode.integration.test.ts   # one provider
```

The suite skips itself when the provider binary or login is missing and says
why. It spends real tokens. Passing a path after `pnpm test:integration --`
does not filter; use `pnpm exec vitest run <file>` for one provider.

With `SWITCH_CONFORMANCE_STRICT=1` a missing binary or a sign-in check that
does not pass fails the suite instead, with the check's own message. CI runs it
that way: `.github/workflows/provider-conformance.yml` runs each provider past
the first five nightly, on the version `scripts/install-pinned-cli.sh` pins,
signed in from the repository secret `PROVIDER_ENV_<ID>` (the workflow's header
says what each holds), and tables the scores. A provider without its secret is
reported as not run.

## Known provider limits (verified 2026-09-05)

| Provider | Version | Conformance | Limit |
|---|---|---|---|
| opencode | 1.18.27 | 10/10 | Auto-answers doom-loop and subagent asks in `full-access` with `once`, never `always` (OpenCode remembers `always` per directory). Config isolation only via `XDG_CONFIG_HOME`. |
| claude | 2.1.260 | 10/10 | `AskUserQuestion` is offered to a session **only while a `canUseTool` callback is registered** — in `default` and `bypassPermissions` alike — so the adapter registers one in every mode and filters the SDK's `CLAUDE_SDK_CAN_USE_TOOL_SHADOWED` warning rather than obeying it. A mid-turn message is queued after the running turn, not folded into it; the adapter keeps the turn open until every queued send is answered. |
| codex | 0.153.2 | 9/10 | `request_user_input` only works in Plan mode, so `user-input` is skipped. Subagents need `--enable multi_agent_v2`. `turn/steer` joins the running turn. |
| antigravity (ACP) | agy 1.5.1 | 9/10 (2026-11-05) | `subagent` is skipped: it runs past the 300 s deadline, as it did on antigravity-acp 1.1.1. |
| antigravity (ACP) | agy 1.5.17 | 3/3 run (2026-11-25) | Only `simple-turn`, `interrupt` and `steer-mid-turn` were run, after steering was turned on. `steer-mid-turn` now joins the running turn (`steeredInto`) rather than queueing. |
| antigravity (legacy `antigravity-acp`) | antigravity-acp 1.1.1 | 9/10 (2026-10-11) | `subagent` is skipped: `invoke_subagent` runs past the 300 s deadline, on main's adapter as on the generic one. `mcp-registered` passes on the generic adapter and timed out on main's. |
| copilot (ACP) | 1.0.105 | 9/10 (2026-11-05, Mistral's `mistral-medium-latest` through `COPILOT_PROVIDER_BASE_URL`) | `user-input` is skipped: `ask_user` is not among the tools Copilot gives the model over ACP, even when the client declares form elicitation. Copilot takes MCP servers over HTTP and SSE only, and drops a stdio one with a warning in its log; Switch serves its tools over HTTP. Mistral needs `COPILOT_PROVIDER_WIRE_API=responses` (on chat completions it refuses Copilot's sampling) and `copilot config effortLevel high` (without reasoning, the model wrote the `approval-declined` command out as text instead of running it). |
| copilot (ACP) | 1.0.124 | 8/10 (2026-12-09, two full runs alike, on a test account's own Copilot seat, GitHub's models) | Signed in with `copilot login --device-code`, the token in `config.json` (`storeTokenPlaintext`). Passed: `simple-turn`, `file-write-full-access`, `approval-required`, `approval-declined`, `interrupt`, `steer-mid-turn`, `resume`, `mcp-registered`. `user-input` is skipped as on 1.0.105. `subagent` failed on the seat, not the adapter: the model delegated to Copilot's `explore` agent, whose default model (`gpt-6-luna`) the seat does not offer, so Copilot ended that subagent `400 The requested model is not supported` and the adapter reported it failed, as it should; the model then retried with a `general-purpose` subagent that ran. Setting the `explore` agent's model to `inherit` in Copilot's settings got the same refusal. A seat whose plan offers the agent's default model is expected to pass it, as the 2026-11-05 run did on BYOK. Each prompt spends a premium request. A run in a new folder was never asked to trust it. |
| qwen (ACP) | qwen-code 0.26.1 | not recorded (2026-10-27) | No model account was signed in, so no real model turn ran. Against the real CLI with a scripted local OpenAI-compatible model in place of one, the suite passed 10/10. `subagent` passes only when the model calls `agent` directly: called through Qwen's deferred `tool_call` tool, the item starts as a tool call and is named `agent` only in a later update, so no `item.started` of type `subagent` arrives. |
| qwen (ACP) | qwen-code 0.26.1 | 7/10 (2026-10-27) | Run on Google's free Gemini API (gemini-flash-lite-latest) as an OpenAI-compatible provider, through a local endpoint. Passed: `simple-turn`, `file-write-full-access`, `interrupt`, `steer-mid-turn`, `resume`, `user-input`, `mcp-registered`. `approval-required`, `approval-declined` and `subagent` did not pass, and Qwen's own chat history shows why: the model said it would run the command and stopped, answered "declined" without trying, and called `agent` without its required `description`. None of them reached a permission request. They are not skipped, because a stronger model is expected to pass them. |
| qwen (ACP) | qwen-code 0.26.1 | 9/10 (2026-11-02) | Run on Google's free Gemini API as an OpenAI-compatible provider, through a local endpoint. Passed on 2026-10-27 with gemini-flash-lite-latest: `simple-turn`, `file-write-full-access`, `interrupt`, `steer-mid-turn`, `resume`, `user-input`, `mcp-registered`. Passed on 2026-11-02: `approval-required` and `approval-declined` (gemini-3.8-flash was asked for, but every answer came from gemini-3.6-flash after the endpoint fell back on busy errors). In `subagent` the model delegated correctly through Qwen's deferred `tool_call` and the subagent returned its answer, but the check timed out: the adapter emitted no `item.started` for a subagent that is named only in a later update. The generic ACP adapter now starts such an item again under its real type. With the real CLI and a scripted model replaying that run, `subagent` passes with the fix and times out without it. It has not been rerun on a real model since the fix. |
| qwen (ACP) | qwen-code 0.26.1 | 9/10 (2026-11-02) | Run on Google's free Gemini API as an OpenAI-compatible provider, through a local endpoint. Passed on 2026-10-27 with gemini-flash-lite-latest: `simple-turn`, `file-write-full-access`, `interrupt`, `steer-mid-turn`, `resume`, `user-input`, `mcp-registered`. Passed on 2026-11-02: `approval-required` and `approval-declined` (gemini-3.8-flash was asked for, but every answer came from gemini-3.6-flash after the endpoint fell back on busy errors). In `subagent` the model delegated correctly through Qwen's deferred `tool_call` and the subagent returned its answer, but the check timed out: the adapter emitted no `item.started` for a subagent that is named only in a later update. The generic ACP adapter now starts such an item again under its real type. With the real CLI and a scripted model replaying that run, `subagent` passes with the fix and times out without it. A real-model rerun after the fix passed both approval checks again (gemini-3.8-flash and gemini-3.7-flash answering), but its `subagent` call did not take the deferred path: with the free quota used up, the fallback model called `agent` without its required `description` and Qwen refused it. |
| qwen (ACP) | qwen-code 0.29.7 | 10/10, then 9/10 twice (2026-12-09), on a Qwen model | **Run on Qwen3 Coder Next** (`qwen.qwen3-coder-next`) on Amazon Bedrock's OpenAI-compatible endpoint, signed in with nothing but `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `OPENAI_MODEL` (no `~/.qwen/settings.json`), as a model provider key gives it. The first run passed all ten. In the other two only `subagent` failed, both times on the model: once it read the file itself despite being told not to, once it called `agent` without its required `description`, so the subagent item ended failed. The same suite on `qwen.qwen3-235b-a22b-2507` passed 8/10: `subagent` as above, and in `mcp-registered` it asked Tool Search for `echo` rather than the server's tool. On Claude Sonnet 5 through Bedrock's Anthropic-compatible endpoint (`ANTHROPIC_*`), 10/10 and then 9/10, `subagent` again. |
| cursor (ACP) | 2026.10.01 | not recorded | The account used hit Cursor's usage limit, so no model turn ran. The suite runs `grok` where it is installed, else `agent`; set `XAI_API_KEY` (Grok Build) or `CURSOR_API_KEY` (Cursor's CLI) in the shell to run it with a key; the test passes both through. Grok Build 1.0.106 has not been run: no xAI account was at hand. |
| deepseek-harness (ACP) | dsh 0.2.1-rc.5 | 8/10 (2026-11-05), not on DeepSeek's API | **Run without a DeepSeek API key:** dsh 0.2.1-rc.5 ran deepseek-v4-1-flash through an OpenAI-compatible gateway, from a custom `$DSH_HOME` profile adding a pi-ai route and turning off `deepseek-llm-api-extensions`; dsh's built-in `deepseek-official` route was not exercised. `interrupt` is skipped: the harness sends a message only once it is committed, so the counting turn's first text arrives as the turn ends; a separate real-CLI test interrupts a running command. `user-input` is skipped: no ask-the-user tool over ACP. `approval-required` and `approval-declined` passed in the recorded run but timed out in some earlier full runs: outside full access every command asks, and when the model runs a second command to check its work, that one asks too while the scenario answers only the first. Outside full access a subagent's gated calls are refused, with that reason (dsh pins a subagent's approval policy to `never`). Run with `DEEPSEEK_API_KEY` (and `DEEPSEEK_BASE_URL`, `DSH_HOME` if used) in the shell; the test passes them through. |
| deepseek-harness (ACP) | dsh 0.2.2-rc.5 (pinned) | 9/10 on Amazon Bedrock (2026-12-09), not on DeepSeek's API | Run on `eu.anthropic.claude-sonnet-5` through the route a `model-key` login gives a session, and nothing else: `SWITCH_DSH_LOGIN_ROUTE={"provider":"amazon-bedrock","model":"eu.anthropic.claude-sonnet-5"}`, a Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION`, a fresh `HOME` with no `$DSH_HOME` profile. The test passes those through. Passed: `simple-turn`, `file-write-full-access`, `approval-required`, `approval-declined`, `interrupt`, `steer-mid-turn`, `resume`, `subagent`, `mcp-registered`; the real-CLI block passed 6 of 6 that apply (both gate tests, a declined command not running, the workflow asking first, a subagent writing in full access, interrupting a running `sleep 90`). `interrupt` is no longer skipped: 0.2.2-rc.5 sends the counting turn's text as it is written, and the scenario passed 4 runs of 4. `user-input` stays skipped. The chosen-model test skips on a route that does not pass the `DEEPSEEK_BASE_URL` proxy it reads. **Not run on DeepSeek's own API:** that needs a DeepSeek API key (platform.deepseek.com), in `DEEPSEEK_API_KEY` in the shell or the CI secret `PROVIDER_ENV_DEEPSEEK_HARNESS`; with one, the chosen-model test runs too. |
| pi | 1.5.0 | 8/10 (2026-11-05) | Run with `mistral/devstral-medium-latest`: set a provider's API key in the shell (the test passes `*_API_KEY` through), `SWITCH_PI_MODEL` to a `provider/model` that `pi --list-models` shows, and `SWITCH_PI_BIN` to run a `pi` other than the one on the PATH. Pi has no tool that asks the user (its `question` tool is an example extension, which errors outside the TUI) and no subagent tool, so `user-input` and `subagent` are skipped. Pi never asks before a tool runs: the Switch extension asks the adapter about every call, and auto mode approves edits and asks before commands, as Pi has no automatic review. A mid-turn message queues as its own turn. Without a credential Pi still starts, on a placeholder model that refuses every prompt, so the adapter reads the model from `get_state` and asks for a sign-in. |
| pi | 1.8.0 | 8/10 on Amazon Bedrock (2026-12-09) | Run on `amazon-bedrock/eu.anthropic.claude-sonnet-5` with short-lived AWS credentials and `AWS_REGION` in the shell, which the test now passes through with the other variables a host passes every provider. `user-input` and `subagent` are skipped for the reasons above, which still hold in 1.8.0. The chosen-model test passed with `SWITCH_PI_SECOND_MODEL=amazon-bedrock/eu.anthropic.claude-haiku-4-5-20251001-v1:0`. The sign-in check reports `Signed in to amazon-bedrock.` once AWS credentials are in the environment, and signed out without them. |
| pi | 1.8.0 | 8/10 on Amazon Bedrock with a Bedrock API key (2026-12-09); every scenario Pi can run passed | Run on `amazon-bedrock/eu.anthropic.claude-sonnet-5` with a short-term Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION`, the variables Switch's "model provider + key" login sets, and `PI_CODING_AGENT_DIR` on a scratch folder. **Why 8/10 meets the bar** (at least 9/10, or every scenario the CLI can run): the two missing scenarios are skipped because Pi has no such tool (`pi --help` lists only read, bash, edit and write; its question and subagent tools are example extensions), not because Switch's adapter fails them, so 8/8 of the scenarios Pi can run is the most it can score. Three full runs: one passed all eight; in two, `approval-declined` timed out, and it passed on its own and with the scenarios before it. In a passing run Pi asks once, is declined and answers "declined". The failing runs' events were not captured, so why they waited out the 300 s is not known. The chosen-model test passed with `SWITCH_PI_SECOND_MODEL=amazon-bedrock/eu.anthropic.claude-haiku-4-5-20251001-v1:0`. |
| kiro (ACP) | 3.0.0 | 9/10 (2026-11-04) | Kiro runs Switch's sessions on its V3 engine (it recognises the client); the run with the engine forced to V3 by flag matched. `user-input` is skipped: Kiro offers its `user_input` tool only in its spec workflows, so in the default `vibe` mode (and V2's default agent) it asks in prose and ends the turn. Once, the first session after a controller started was refused `session/set_model` (its `session/new` named no `model` option yet); the host's retry started it, and six more starts with a model did not repeat it. The suite skips itself until `kiro-cli whoami` says signed in; set `KIRO_API_KEY` in the shell to run it with a key, which the test passes through. |
| kiro (ACP) | 3.10.0 (pinned) | not recorded (2026-12-09) | No Kiro account was signed in, so no model turn ran. Checked signed out on 3.10.0: install, `--version`, `whoami` signed out and with a made-up `KIRO_API_KEY` (which it takes as given), the device flow printing its page and code without a terminal, and `kiro-cli acp` starting a session on that made-up key (`session/new` succeeds; only a turn would fail). The CI lane runs once `PROVIDER_ENV_KIRO` holds a `KIRO_API_KEY`, which needs a paid Kiro plan. |
| mistral-vibe (ACP) | vibe-acp 3.1.0 | 10/10 (2026-11-06) | Run on Vibe's default model, Mistral Medium 3.5 (`mistral-vibe-cli-latest`), with the key in `$VIBE_HOME/.env`. A key set as `MISTRAL_API_KEY` in the shell works too; the test passes it, and `VIBE_HOME`, through. |
| mistral-vibe (ACP) | vibe-acp 3.2.2 | 10/10, then 9/10 twice, on Amazon Bedrock (2026-12-09), not on Mistral's API | **Run without a Mistral account:** Vibe ran Devstral 2 (`mistral.devstral-2-123b`) on Bedrock's OpenAI-compatible endpoint (`bedrock-mantle.eu-central-1.api.aws/v1`), named as a `[[providers]]` entry (`api_style = "openai"`, `api_key_env_var = "AWS_BEARER_TOKEN_BEDROCK"`) and a `[[models]]` entry made `active_model` in `$VIBE_HOME/config.toml`, with a Bedrock short-term API key in the shell. The test now passes every variable a host passes (`PROVIDER_ENV_VARS`), not only `MISTRAL_API_KEY` and `VIBE_HOME`. The first run passed all ten. In the second, `resume` failed on the model's answer: asked for the secret word after the resume, it answered `pelican` for `pelican-SWITCH_CONFORMANCE_OK`, so the history was read but the word cut short. In the third, `approval-declined` timed out: told it might not be allowed, Devstral answered "declined" without trying the command, so no approval was raised. Vibe's own sign-in through Mistral's API, and its default models, were not run. |
| goose (ACP) | 1.57.0 | 9/10 (2026-11-04, Amazon Linux 2023) | `user-input` skipped: Goose uses ACP form elicitation, which the generic client does not advertise (`userInput: false`); without the skip the scenario times out at 180s waiting for `user-input.requested`. Real-CLI scenarios run one at a time with 65s spacing; full back-to-back suite can hit Gemini free-tier limits. |
| goose (ACP) | 1.62.0 | 9/10 on Amazon Bedrock (2026-12-09, macOS), twice | Run first with `GOOSE_PROVIDER: aws_bedrock` and `GOOSE_MODEL: eu.anthropic.claude-sonnet-5` in Goose's config and short-lived AWS credentials and `AWS_REGION` in the shell, then again with no config file at all and only what a `model-key` login for Amazon Bedrock gives a session: `GOOSE_PROVIDER=aws_bedrock`, `GOOSE_MODEL`, `GOOSE_DISABLE_KEYRING=1`, a Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION`. The test passes those through with the other variables a host passes every provider. Passed both times: `simple-turn`, `file-write-full-access`, `approval-required`, `approval-declined`, `interrupt`, `steer-mid-turn`, `resume`, `subagent` and `mcp-registered`. `user-input` is skipped as above: 1.62.0 still asks through ACP form elicitation. The sign-in check finds the key in the environment, so it reads signed in; with neither AWS credentials nor a Bedrock key in it, it reads "could not confirm" rather than signed in. |
| cline (ACP) | 3.0.74 | 8/10 on Cline's free `nvidia/nemotron-3.5-lightning:free` (2026-11-06; 6/10 on the first of two runs). 4/10 on Groq's free tier (2026-11-05) | Signs in over ACP only with a Cline account, ClinePass or a ChatGPT subscription, or with `CLINE_API_KEY` (then `CLINE_PROVIDER` and `CLINE_MODEL` can pick another provider); a key saved for another provider with `cline auth` is not used. Sessions run in a hub daemon that reads `CLINE_MCP_SETTINGS_PATH` once, so each session gets a daemon of its own. No question tool over ACP, so `user-input` is skipped. Set `CLINE_TEST_MODEL` to pick the model for the suite; without it Cline uses its own default, which needs account credits. ACP model ids carry `:free` where the CLI's carry `-free`. With the free model, `file-write-full-access` and `mcp-registered` each failed once in two runs (`mcp-registered` passes alone). On Windows Cline runs commands in PowerShell 5.1, whose `>` writes UTF-16: `approval-required` fails there, because the model retries after reading the file and the suite answers only the first approval. On Groq, the `reasoning_content` Cline sends back after a tool call is refused, and the free tier's 8000 tokens a minute is about one Cline call. |
| cline (ACP) | 3.0.76 | 9/10 on Amazon Bedrock (2026-12-09; 8/10 on the first of two full runs) | Cline's ACP mode starts a session only with a Cline account, ClinePass, a ChatGPT subscription or a non-empty `CLINE_API_KEY`, and with `CLINE_PROVIDER=bedrock` it sends that key to Bedrock as a bearer token unless the saved Bedrock settings say `"aws": {"authentication": "iam"}`. Run with that saved setting, `CLINE_PROVIDER=bedrock`, a placeholder `CLINE_API_KEY`, short-lived AWS credentials and `AWS_REGION`, and `CLINE_TEST_MODEL=eu.anthropic.claude-sonnet-5`. A host now passes `CLINE_PROVIDER` and `CLINE_MODEL` on to Cline; without them an agent on a controller started on Cline's own provider and refused the Bedrock model (`Unavailable model`). `approval-declined` timed out in two of four runs: Sonnet 5 sometimes answers "declined" without trying the command, so no approval is raised. A real Bedrock API key as `CLINE_API_KEY` (the bearer route) hung with no answer on 3.0.76, though the same key worked against Bedrock directly. `user-input` is skipped as above. |
| cline (ACP) | 3.0.76 (pinned) | 8/10 on Amazon Bedrock through a `model-key` login (2026-12-09; three full runs: 7/10, 8/10, 8/10) | No Cline config at all, only what a `model-key` login for Amazon Bedrock gives a session: a Bedrock API key as `CLINE_API_KEY`, `CLINE_PROVIDER=bedrock`, `CLINE_MODEL=eu.anthropic.claude-sonnet-5` and `AWS_REGION`, with sessions in the `cline --acp` process (`CLINE_SESSION_BACKEND_MODE=local`). The bearer route works on 3.0.76 with no saved settings, and no placeholder key or saved `"authentication": "iam"` is needed. Passed in every full run: `simple-turn`, `file-write-full-access`, `interrupt`, `steer-mid-turn`, `resume`, `subagent` and `mcp-registered`; `approval-required` in two of three (and in a targeted rerun). `approval-declined` timed out in all three: Sonnet 5 answers "declined" without trying the command, so no approval is raised. In six targeted reruns it tried, and the decline was handled (the tool fails with "User rejected", the turn completes, no file), two times. `user-input` is skipped as above. |
| junie (ACP) | 26.11.3 (3959.5) | 8/10 (2026-11-07) | Run with `JUNIE_ANTHROPIC_API_KEY` and `JUNIE_LLM_PROVIDER=anthropic` (Claude Sonnet 5). `user-input` is skipped: Junie asks through ACP elicitation, which the generic adapter does not implement. `approval-declined` is skipped: told it may not be allowed to run the command, Junie in Safe mode answers "declined" without attempting it, so no approval is raised; declining is covered by the unit tests. A JetBrains account without a Junie licence (Junie's log: `NoLicense detected after login`) offers no model and refuses every prompt with `model_not_available`, and a Junie API key from such an account reports `api_key` with the full catalogue but every model call fails with `NO_LICENSE`; the sign-in check reports the former as unusable. |
| junie (ACP) | 26.12.1 (4289.3), the pinned build | 7/10 passed, 3 skipped (2026-12-09; three runs on Amazon Bedrock, no JetBrains account) | **Run without a JetBrains account or licence:** a custom model profile in `$JUNIE_HOME/models/` (`"apiType": "Anthropic"`, `baseUrl` Bedrock's Anthropic-compatible endpoint in eu-west-1, model `anthropic.claude-sonnet-5` with `anthropic.claude-haiku-4-5` as its faster model, `apiKey` `${JUNIE_BEDROCK_TOKEN}`, a Bedrock API key), `JUNIE_MODEL=custom:<profile>`, and `JUNIE_DATA` for the launcher when its builds are not under `$HOME`. Passed every run: `simple-turn`, `file-write-full-access`, `approval-required`, `interrupt`, `steer-mid-turn`, `resume` and `mcp-registered`. `user-input` and `approval-declined` are skipped as for 26.11.3. `subagent` is skipped on a model of one's own (a `custom:` model or a provider's key): Junie then offers only its `junie-cli-docs` subagent, so the model reads the file itself, and the scenario passed in one of three runs (timing out in the other two). With a Junie licence or `JUNIE_API_KEY` it still runs. |
| droid (ACP) | not recorded | not recorded | No run is recorded yet. The suite skips `user-input` (over headless ACP Droid cancels its own AskUser tool), `steer-mid-turn` (a prompt sent during a running turn is refused with -32600) and `subagent` (not offered over ACP). It runs on `custom:gemini-flash-lite-latest-0` unless `DROID_MODEL` names another model, with `FACTORY_API_KEY` or a saved `droid` sign-in. The sign-in check recognises signed out by droid 1.5.0's wording. |
| hermes (ACP) | 1.0.0 | 6/10 (2026-12-09), on a local model, not a vendor's | **Run without any account:** Hermes ran Qwen3 8B through Ollama on the same Mac, as a custom OpenAI-compatible endpoint with a 64k context, and with `tools.tool_search.enabled: off` (with Tool Search on, the 8B model kept calling its `tool_call` bridge wrongly and every tool scenario timed out). Passed: `simple-turn`, `file-write-full-access`, `interrupt`, `steer-mid-turn`, `resume`, `mcp-registered` (`mcp-registered` failed once when Hermes' gateway, busy with the earlier scenarios' turns, answered `session/new` with an internal error, and passed alone). `approval-required` and `approval-declined` are skipped: Hermes asks only before the commands its patterns flag, and runs `echo … > file` unasked in every mode. `user-input` is skipped: Hermes' ACP toolset leaves out `clarify`. `subagent` failed: the model passed `delegate_task` its `context` as an object and Hermes raised on it, so the subagent item, typed correctly, ended failed. Set `HERMES_TEST_MODEL` and `HERMES_TEST_TIMEOUT_MS` for a slow model; the test passes `HERMES_HOME` and the common provider keys through. |
| muse (MSP) | 1.4.28 | 10/10 (2026-12-11, subscription login via `auth.json`) | All ten scenarios passed (`simple-turn`, `file-write-full-access`, `approval-required`, `approval-declined`, `interrupt`, `steer-mid-turn`, `resume`, `user-input`, `subagent`, `mcp-registered`). `approval-required` and `auto-accept-edits` pass `permissionProfile: ':ask-me'` so Muse's LLM approval judge does not auto-approve prompts; `auto` uses the default `:auto-review` profile. Mid-turn messages queue via `turn/start` (`ifBusy: 'queue'`, `capabilities.steering = false`). Open `subagent` items are settled when their `result` arrives on `item/updated` or at `turn/completed`. |
| antigravity (retired `agy` adapter, kept for history) | 1.2.4 | 7/10 | Headless `agy` has no prompt channel at all: a tool that needs permission is auto-denied, so `approval-required` and `approval-declined` are skipped and the mode emits a `runtime.warning` at session start. `ask_question` is skipped by the CLI, so `user-input` is skipped. No steering — a mid-turn message queues as its own turn. No in-process cancel: an interrupt kills the process and the next turn respawns on `--conversation`. File tools run in the CLI's own scratch workspace unless `--add-dir <cwd>` is passed. Attachments are passed as file paths in the prompt text: the stream-json input accepts `text` blocks only and rejects `image`. Outside `full-access` a staged attachment is unreadable until its directory is passed as another `--add-dir`, which only takes effect at launch, so such a turn respawns first. A file the `download_attachment` Switch tool fetches lands under `~/.switch/sessions/<runtime pid>/media`, a directory named after a process the adapter never sees and created mid-turn, so outside `full-access` the session is given `~/.switch/sessions` at spawn and those downloads are readable without a respawn. |

## ACP providers

Cursor, Antigravity, DeepSeek Harness, GitHub Copilot, Kiro, Mistral Vibe, Goose, Qwen Code, Factory Droid, Cline, Junie and Hermes run on one adapter, `src/acp/acp-adapter.ts`, which
covers the protocol and chooses behaviour from what the agent advertises in
`initialize` and `session/new`:

- resume uses `session/load` when the agent advertises `loadSession`, else
  `session/resume` when it advertises `sessionCapabilities.resume`, else asks
  the host for a fresh conversation;
- a `model` select in the session's config options is set with
  `session/set_config_option`; otherwise `session/set_model` is used against
  the session's `models` list;
- attachments go as `image`, `audio` or embedded `resource` blocks only where
  the agent (or its hooks) says it takes them, else as `resource_link`.

Everything else that differs between CLIs is in its hooks file
(`src/cursor/cursor-adapter.ts`, `src/antigravity/antigravity-adapter.ts`,
`src/deepseek-harness/deepseek-harness-acp.ts`, `src/copilot/copilot-acp.ts`, `src/kiro/kiro-acp.ts`, `src/mistral-vibe/mistral-vibe-acp.ts`, `src/goose/goose-adapter.ts`, `src/qwen/qwen-acp.ts`, `src/droid/droid-adapter.ts`, `src/cline/cline-adapter.ts`, `src/junie/junie-adapter.ts`, `src/hermes/hermes-acp.ts`):
binary and arguments, the `authenticate` method, the mode for each runtime
mode, how a tool call names its MCP server, sign-in checks, and vendor
extensions.

Permission requests follow one policy for every ACP agent. A tool on an MCP
server the session registered is allowed once without asking, as is
everything in `full-access` and edits in `auto-accept-edits`. Otherwise the
person is offered allow once, allow for this session and reject; options
whose name or id names a permanent or future policy are never offered. A request whose tool
call names only its id is described and decided by the call the agent
announced: its title, and whether it runs a command or edits a file.

**Cursor** extensions: `cursor/ask_question` (several questions, multi-select),
`cursor/create_plan` (an approval with the plan as its detail),
`update_todos`, `task` and `generate_image`, each with and without the ACP `_`
prefix. The CLI and default model used for verification did not expose its
AskQuestion tool, so `user-input` is skipped in its conformance run.

**Antigravity** runs Google's `agy` as `agy acp`, with the user's own profile
and sign-in (the OS keychain), so the launch sets nothing up. `agy` signs
itself in when it starts, and refuses `session/list` with `Authentication
required` when it could not. The sign-in check asks exactly that and never
calls `authenticate`: Google's methods open a browser, and `agy` keeps the
method it is sent, so even the API key method would move a user signed in
with Google onto the key for good. A session start sends `authenticate` with
`gemini-api-key` only when the environment has `GEMINI_API_KEY` and
`session/list` was refused. Questions arrive as ACP form elicitations
(`elicitation/create`), which the adapter announces it can answer: each field
with offered answers is a question, the `<field>_other` text `agy` adds beside
it is that question's typed answer, and any other text field is a question
answered by typing. `agy`'s modes are `default`, `accept-edits` and `plan`:
auto mode is `accept-edits`, and full access is `default` with every request
approved by the adapter. A session that advertises no modes is left in its
own. A hosted Antigravity login (the token file of the legacy runtime) is
refused for an `agy` target with an error saying how to sign in there,
rather than written where `agy` never reads it.
A legacy `antigravity-acp` install still runs in its own profile directory
(`GEMINI_HOME`) with its `auto_edit` and `yolo` modes, questions as permission
requests whose tool call id starts with `interaction_`, and its old sign-in
check; its sign-in command is `antigravity-acp --login`, and Update installs
`agy` over it. Native session ids are stored with an `acp:` prefix; a
conversation saved by the retired CLI runtime starts fresh.

**DeepSeek Harness** (`dsh --profile acp`) reports every tool call as kind
`other` titled with the tool's name, so its hooks type `bash`/`pwsh` as
commands, `write`/`edit` as file changes and `subagent` as a subagent, title
them by their command or file, and read the MCP server from an
`mcp__<server>__<tool>` name. By itself it asks only to widen its sandbox, so a
command that writes no file would run unasked. Outside full access its launch
therefore mounts a small dsh plugin (`--patch`) on the harness's documented
`tools/pre-execute` gate, which makes every tool ask through dsh's approval
service except a short list that only reads or searches files or manages the
agent's own notes and subagents (`workflow`, `web_fetch`, `web_search`, MCP and
unknown tools all ask). The ACP bridge waits for a service the gate provides,
so dsh refuses to start if it does not load, and a gated launch refuses a dsh
version the gate was not verified with. A widened command asks twice: at the
gate, then for dsh's own widening. The runtime mode decides each request, as
for any ACP agent. Outside full access a subagent's gated calls are refused,
saying why (dsh pins its approvals to `never`), and auto-accept-edits refuses to
start in a directory holding dsh's own settings. Background commands are off (`tool-bash` `enableRunInBackground: false`), since an
interrupt (`session/cancel`) does not stop a background job; a foreground command
that outlives its timeout still becomes one. Every session is created in dsh's own `workspace-write` mode,
because dsh fixes a conversation's mode when it creates it and keeps it on
resume; a call beyond the workspace asks to be widened, and a write widened past
the workspace is not an edit auto-accept-edits allows. Its sign-in check reads
where the harness finds `DEEPSEEK_API_KEY` (its saved credentials, the
environment, the project's `.env`, then `$DSH_HOME/.env`) without starting it,
since `initialize` offers no auth methods either way, and reports a credentials
file dsh would refuse (an unversioned one included). A key saved there is used
over `DEEPSEEK_API_KEY`, so with both the check warns that a key given through
Switch is unused; a login given or rechecked is tried with one headless turn,
with the saved credentials turned on as the ACP profile has them. `dsh web`, its
sign-in, serves its Web UI until stopped, so Console offers the key form: a
DeepSeek API key, or a model provider's key (`model-key`: Anthropic, OpenAI,
each maybe at another endpoint, or Amazon Bedrock) with its model. That route
reaches a session as `SWITCH_DSH_LOGIN_ROUTE`, which the launch and the
sign-in test turn into a `--patch` overlay naming pi-ai's route for the default
model and for the ACP server's own model setting (both must point at it), so
the person's own `$DSH_HOME` profile does not decide where the turns go. Below
Node 24.9 (0.2.2-rc.5's `engines`; 0.2.3 asks for 24.22.3) the check says so,
and where dsh prints nothing on that Node (22.13 to 22.17, 24.0 and 24.1, which
lack `import.meta.main`) it reads the provider as unusable and a launch refuses
with the same words. Model choices are its `[provider, model]` route pairs. It
is not offered on Windows until verified there, and it stays behind the
`additional_agent_providers` flag. On Switch Cloud the box's provider gateway
holds its login: a DeepSeek key is fronted as DeepSeek's Anthropic-shaped API
(`$DEEPSEEK_BASE_URL` and `$DEEPSEEK_SEARCH_BASE_URL` at the gateway), a model
provider's key as that provider, the route's endpoint being the gateway (for
Bedrock too, through pi-ai's runtime endpoint). Promoting it out of the flag
means a conformance run of 9/10 or better on its release (on DeepSeek's own
API, which needs a key), moving `DSH_INSTALL_VERSION` and
`DSH_GATE_VERSIONS` to it, setting `flag=None` on its core entry and dropping it
from `PROVIDER_FLAGS` and `test_it_gates_exactly_the_additional_providers`.

**GitHub Copilot** runs `copilot --acp --stdio`. Its `initialize` lists
`copilot-login` whether or not it is signed in, so the sign-in check reads
what Copilot would use, in Copilot's order: a model provider of one's own
(`COPILOT_PROVIDER_BASE_URL`, which also needs `COPILOT_MODEL`), then
`COPILOT_GITHUB_TOKEN`, then the account `copilot login` recorded in
`config.json` under `COPILOT_HOME` or `~/.copilot`. The token itself is kept in
the system credential store, which the check does not open, so such a login
reads as unconfirmed until a test prompt (`verifySignIn`) tries it; with
`storeTokenPlaintext` in `settings.json` it is in `config.json`
(`authTokens`), and reads as signed in. `GH_TOKEN` and
`GITHUB_TOKEN` are not passed to sessions: they are usually a git or gh token,
and would outrank the saved login. Its session modes are workflows, so none is
set; auto mode is its Assisted review (the `allow_all` session option). It
asks no trust of a new folder over ACP (1.0.124), so it has no trust service.
A failure an organization's Copilot policy causes (the CLI, MCP servers or a
model turned off for the seat) ends with a line saying to ask the org's
Copilot admin (`explainFailure`).

Signing in without a terminal: Console runs `copilot login --device-code`
(`deviceLoginCommand`), asks once more when GitHub refuses the first request
for a code ("Failed to request device code: Bad Request", which 1.0.124 gets
now and then), and fails a sign-in that ends "Login succeeded, but the token
was not saved": Copilot found no keychain it could use (on macOS, its prompt
was cancelled) and was not allowed plain text. Console leaves the person's own
`~/.copilot/settings.json` alone; it says so, and offers the token form. A
machine nobody sits at signs in through a browser with the same device flow in
a `COPILOT_HOME` of its own whose `settings.json` sets `storeTokenPlaintext`,
reads the OAuth token from its `config.json`, and is given it as
`COPILOT_GITHUB_TOKEN`, which Copilot takes as it takes a fine-grained token.
An MCP tool is
announced as `<server>-<tool>` while its permission request names only
`<tool>`, so a request is placed on a session server only when the two names
agree exactly. The task tool, the only one whose input names an agent type, is
shown as a subagent.

**Kiro** runs `kiro-cli acp` with no flags. Kiro 3.0 picks the engine itself:
its `acp.agentEngine` setting (V2 by default), except for a client it knows,
and it knows Switch Console by the `clientInfo` name the adapter sends, so
Switch sessions run on the V3 engine whatever that setting says. The V3 engine
refuses V2's `--agent`, `--model` and `--trust-all-tools`, and none is needed:
what a session can do is read from the handshake on either engine. Both
advertise `loadSession`, images and HTTP MCP in `initialize`; V3 also lists
its `_kiro/…` extension methods and session `close`/`fork`, and puts the model
in a `model` config option beside its `mode` and `autopilot` options. V2's
modes are its agents (`kiro_default`, `kiro_planner`), V3's are workflows
(`vibe`, `spec`, `plan`…); neither is a permission level, so no mode is set and
the runtime mode is applied to permission requests. V3 logs that it refreshes
its access token through its host (`_kiro/auth/getAccessToken`), but
`kiro-cli` answers that itself from its own login: no token request reaches
Switch.

Signed out, `kiro-cli acp` answers `initialize` itself, on every engine, with
the single auth method `kiro-login`, and refuses `session/new` with "run
`kiro-cli login`". The sign-in check reads `kiro-cli whoami --format json`
(`{"account":null}` and exit 1 signed out, an `accountType` signed in,
`ApiKey` for a `KIRO_API_KEY`) and falls back to that handshake when it cannot
read the answer; it never sends `authenticate`. `KIRO_API_KEY` is passed
through from the machine, and is a login Switch can give a machine (Kiro API
keys come with paid Kiro plans only). `whoami` takes a key as given, even a
made-up one, and so does `kiro-cli acp`, which starts a session on any key;
Recheck and a login given to the machine try it with `kiro-cli chat
--list-models`, which asks Kiro for the key's profile and models without using
credits ("service error" for a key Kiro does not take, "dispatch failure"
offline, on 3.10.0). A login stored on the machine wins over the key, and
`kiro-cli login` refuses to start while one is set: with both, the check says
signed in and warns that the key is unused (`KIRO_KEY_UNUSED`), which the
device row shows beside "Signed in". A machine nobody sits at signs in through
`kiro-cli login --use-device-flow`, which prints a page and code without a
terminal and leaves the login on the machine; Console's own sign-in runs it
too. The person chooses the account their Kiro account was made with: an AWS
Builder ID (`--license free`, and Kiro's default), Google or GitHub
(`--social google|github`), or IAM Identity Center (`--license pro
--identity-provider <start URL> --region <region>`), the flags 3.10.0 takes by
device flow (`kiroLoginArgs`). A controller that takes the choice says so
(`provider.login.kiro_choice`).

Updates: the session host sets `KIRO_NO_AUTO_UPDATE=1`, which Kiro reads on
Windows only. On macOS and Linux only Kiro's own `app.disableAutoupdates`
setting stops its background updates, so Install from Switch, which installs
the tested release, turns it on in the person's Kiro settings (`kiro-cli
settings --delete app.disableAutoupdates` undoes it). A Kiro installed some
other way keeps its own settings and may update itself.

V3's permission requests name the tool under the request's `_meta.kiro`
(`toolId`, `command`, `mcpTool`) and leave the tool call's `kind` out, so the
hooks copy the kind and the MCP server onto the tool call before the adapter
reads them. Its "Always allow" without a scope is a rule for this session
only, so it is offered as allow for this session; "Always deny" is not offered.
When it does ask a structured question (only in its spec workflows), a
client that does not declare Kiro's own question method gets it as a
permission request whose options are all `allow_once` and which names no
tool; that is asked as a question. On V2 the model list is the session's
`models` list, set with
`session/set_model`; on V3 it is the `model` config option. Sub-agent tasks are tool calls with
`_meta.kiro.kind` set to `agent-subtask`.

**Mistral Vibe** signs in by default with a Mistral account, in a browser
(`vibe-acp --setup` on the machine). Switch gives it a Mistral API key in
`MISTRAL_API_KEY`, which wins over a saved sign-in; Vibe also reads a key from
`$VIBE_HOME/.env` or the OS keyring. Its handshake offers browser sign-in
either way, so its sign-in check asks Vibe's read-only `_auth/status` instead.
Sessions are given no keyring bus and the check runs without one too, so on
Linux a key saved to the Secret Service reads as signed out; use the variable
or the `.env` file there. On Linux every Vibe process is also given
`VIBE_TOKEN_STORE=file` unless the machine sets its own, so a browser sign-in's
tokens are kept under `$VIBE_HOME` where sessions can read them. Every Vibe
process runs with its telemetry off (`VIBE_ENABLE_TELEMETRY=false`) and its
update checks off. `_auth/status` takes a key in the environment as given, so
when a login is given or rechecked, `verifySignIn` sends one short prompt
through `vibe -p` (installed beside `vibe-acp`), not kept as a session, and a
refused key reads as signed out with Vibe's own reason. Vibe's modes are permission profiles:
approval-required is `ask`, auto mode is `smart-approve` (Vibe's own reviewer,
which runs the calls it rates safe and asks about the rest) where the session
offers it and `accept-edits` where not, and full access is `auto-approve`.
Vibe ignores a mode it does not offer, and its config can hide any of them, so
a session that has to ask and is offered no mode that asks is refused. Its
`ask_user_question` tool, which Vibe offers only to a client that answers form
elicitations, asks through the same `elicitation/create` handling as `agy`
(`src/acp/elicitation.ts`). An MCP tool is named `mcp_<server>.<tool>` with the
server name normalised; that alias is mapped back to the one registered server
it can name, and a call it cannot place asks a person. Choosing a model also
saves it as Vibe's `active_model` in `$VIBE_HOME/config.toml`, which a later
Vibe session given no model starts with. Its permission requests name only the
tool call, which the `tool_call` announced before them describes.

**Goose** runs `goose acp`. A new Goose session starts in the machine's
`GOOSE_MODE`, `auto` unless set, which approves every tool call, so every
session is given a mode: `approve` for approval-required and
auto-accept-edits, `smart_approve` for auto mode and `auto` for full access.
Goose keeps it on the session and never writes it to its config. In
`smart_approve` (1.62.0), Goose's model judge reviews only tools with no
read-only annotation. Goose marks its own `shell`, `write` and `edit` as not
read-only, and on each session's start lists them as "ask before" under
`smart_approve` in `permission.yaml`. So every shell command asks, `cat` and
`ls` included, with no judge call; its read-only `tree` runs unasked, and an
MCP tool with no annotation goes to the judge. Goose has no account: a login
is a model provider, a model and that provider's key (`model-key`, which sets
`GOOSE_PROVIDER`, `GOOSE_MODEL`, the key and `GOOSE_DISABLE_KEYRING=1`). The
sign-in check runs `goose info -v` for the provider and model, then looks for
that provider's key in the environment and in `secrets.yaml`. A key kept only
in the system keyring, which it cannot read, is reported as "could not
confirm". A login given or rechecked is tried with one `goose run` prompt. A
`goose` on PATH that is not the Goose agent (pressly/goose, a
database migration tool, installs a binary of the same name) is reported as
such. A permission request carries only a title naming the tool (`shell ·
ls`), so the kind is read from it; `allow_always`, which Goose writes to its
machine-wide `permission.yaml`, is never offered. A tool call from an
extension other than Goose's bundled ones is from a session's MCP server.

**Qwen Code** runs `qwen --acp`. A new session starts in Qwen's `auto` mode,
where its own classifier approves actions without asking. That is how
QwenLM/qwen-code#11887 saw tools run with no permission request. So every
runtime mode sets a Qwen mode explicitly: approval-required is `default`,
auto-accept-edits is `auto-edit`, auto is `auto` (its classifier) and
full-access is `yolo`. In `default`, 0.26.1 asks before shell commands and
file writes, and a declined command does not run. Its "Always Allow in
project / for user" options write a rule to Qwen's settings, so they are never
offered. "Allow All Edits" lasts for the session, so it is offered as allow for
this session. `ask_user_question` arrives as a permission request with the
questions in `_meta.qwenQuestions`, and the answers go back beside the
outcome, keyed by question index. MCP tools are called through its deferred
`tool_call` tool, and the request names only `mcp__<server>__<tool>`, which is
where the server is read from. Its `authMethods` are the same signed in or
out, so the sign-in check starts a session instead: `session/new` loads the
configured provider's credentials, runs no model call and stores nothing
until a prompt. It never sends `authenticate`, which in Qwen clears the
cached credentials first. Switch signs it in with a model provider key
(`model-key`): `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `OPENAI_MODEL` for
OpenAI or any OpenAI-compatible service (Alibaba Cloud Model Studio and
QwenCloud serve Qwen models that way), or the `ANTHROPIC_*` three, which
0.29.7 uses with no `~/.qwen/settings.json`. `DASHSCOPE_API_KEY` or
`QWENCLOUD_API_KEY` alone does not sign it in without one. Qwen OAuth's free
tier ended on 2026-04-15, so a check that finds Qwen set up for it says so
and points to a key, rather than passing on Qwen's advice to sign in there
again.

Each Qwen agent keeps its saved memory to itself. Qwen Code 0.29 keeps the
memory it saves once per machine: user memory in `<base>/memories` and project
memory in `<base>/projects/<working-directory key>/memory`, with `<base>`
being `QWEN_HOME` or `~/.qwen`. So every Qwen agent on a machine read what the
others had saved. Every session now gets `QWEN_CODE_MEMORY_BASE_DIR` set to
`provider-memory` under its agent's own state root (the runtime's
`agentEnvironment`). That is the agent controller's `watchers/<agent id>`, or
Console's room watcher for the agent, here or on its SSH host. The variable
moves memory and nothing else, so Qwen's settings, provider setup and
sessions stay where they were, and removing the agent removes its memory.
Checked with the real 0.29.7 through this adapter, using a scripted
OpenAI-compatible model that saves a fact with `write_file`, as a model does.
One agent saved a fact. A fresh session of a second agent, sharing the same
Qwen home, got no memory catalog and answered "UNKNOWN". A fresh session of
the first agent got its catalog back. Without the variable, the second agent
read the first agent's fact.

**Factory Droid** runs `droid exec --output-format acp`. The runtime modes
map to its autonomy levels: approval-required is `normal`, auto-accept-edits
`auto-low`, auto mode `auto-medium` and full access `auto-high`. The sign-in
check runs `droid doctor --checks auth --json` and reads its `auth.verify`
result; signed out is recognised by droid 1.5.0's wording, and any other
answer is reported as unknown with what doctor said. With `FACTORY_API_KEY`
set, a session authenticates with `factory-api-key`. An MCP tool is named
`<server>___<tool>`, and the server is also read from `_meta.factory.server`.

**Cline** reads its MCP servers from its own settings file, not from
`session/new`, so its `launch` writes the session's servers to a private
temporary `cline_mcp_settings.json` and points `CLINE_MCP_SETTINGS_PATH` at
it; the file is removed when the process exits, and the person's own Cline
settings are not touched. Its sessions run in the `cline --acp` process itself
(`CLINE_SESSION_BACKEND_MODE=local`): otherwise it starts a hub daemon that
outlives it, reads `CLINE_MCP_SETTINGS_PATH` only when it starts, and keeps
running after a single prompt. On Windows Cline
starts a stdio server through the shell, so a command or argument with a space
is quoted. A login Switch gives it is `CLINE_API_KEY`: a Cline API key, or a
model provider's key (`model-key`) with `CLINE_PROVIDER` naming the provider
in Cline's words (`anthropic`, `openai-native`, `gemini`, `bedrock`,
`xai`, `openrouter`, `groq`; never Vertex AI), `CLINE_MODEL` the model and, for
Bedrock, `AWS_REGION`. On Switch Cloud `CLINE_API_KEY` holds the agent's
gateway token, and the gateway's address goes in a provider settings file
(`CLINE_PROVIDER_SETTINGS_PATH`), since Cline reads no endpoint from its
environment. Cline takes
`CLINE_MODEL` only when it lists that model for the provider, and otherwise
starts on the provider's default without a word. Its sign-in check reads that
key or the sign-in Cline saved (`providers.json`) and never calls
`authenticate`. On a login given or rechecked, `verifySignIn` sends one prompt
over ACP with the same environment, in a session folder of its own that it
removes; a model Cline does not list is reported before any prompt is sent.
Tool calls are titled
`<tool>: <input>`, and an MCP tool is named `<server>__<tool>`. Cline reports
`apply_patch` as kind `other`, so `toolKind` names it an edit.

**Junie** runs as `junie --acp=true --skip-update-check`. Its permission
level is its brave mode, a session config option rather than an ACP mode:
Safe (`off`) for approval-required, Auto (`brave-auto`) for auto mode, Brave
(`on`) for full access, chosen from the choices the session offers; its ACP
modes (default, plan) are workflows and are left alone. Junie keeps its state
(its sign-in, allowlist, sessions and logs) in `JUNIE_HOME`, else in `.junie`
under the home the system's user database names, not `$HOME`, so every Junie
process Switch starts (sessions, sign-in checks, the test prompt) gets
`JUNIE_HOME` set to `.junie` in the home it was given, unless one is set
already (`withJunieHome`). An agent run as a user of its own (a controller with
`--separate-users`, a Switch Cloud box) then has a Junie home of its own, and
on the person's own computer, where `$HOME` is their home, Junie keeps using
theirs, with the login they made in a terminal: Junie 26.12.1 keys its macOS
keychain item by the path of its home, so a home per agent there would lose
it. Its "Always allow" writes `allowlist.json` in that home, which every later
run with the same home reads, so `allow_always` and `reject_always` are never
offered: no agent's approval carries over to another. Rules a person adds in a
terminal Junie on the same home do apply to agents that share it. The agent
controller's version probe runs with a home of its own, so it is given
`JUNIE_DATA` under the controller's home, where Junie's curl install keeps its
builds. An MCP tool call is marked with
`_meta.is_mcp_tool_call` and titled `<server>/<tool>` (`echo/switch_echo`), as
is the permission request for it, which is how a Switch tool call is told from
a connector's; the model sees the tool as `mcp_<server>_<tool>`. A delegated
run is a `think` tool call titled "Subagent <name>", shown as a subagent. Junie lists its sign-in methods whether or not one is in
use, so its sign-in check opens an empty session and reads the account Junie
reports for it (`_auth/status_update`). Junie first reports `none` ("Not
ready") while its account settles and then the account, so a `none` only
counts once nothing better has followed within 10 s. An account that JetBrains
AI authorises no model for (no Junie licence, trial or key) is reported as
`unconfigured` with sign-in marked as no help, since Junie would refuse every
turn with `model_not_available`. `authenticate` is never sent, since for the
account method it is the browser sign-in itself. A `JUNIE_API_KEY` in the
environment counts as signed in; whether its account has an active JetBrains
AI subscription only a model call can tell, and without one Junie cancels the
turn after `NO_LICENSE` from every model. So a key given or rechecked is tried
with one task (`verifyJunieSignIn`, `--output-format json` in an empty folder;
on a provider's key with no `JUNIE_MODEL` the task is given the model an empty
session picks, since a task picks none and answers "Cannot find authorization"):
`junie list-models` lists the same catalogue whatever the key, and with none. A provider key of one's own
(`JUNIE_ANTHROPIC_API_KEY`, `JUNIE_OPENAI_API_KEY`, …) needs no subscription,
but Junie prefers its JetBrains provider whenever an account is logged in, so
such a setup also sets `JUNIE_LLM_PROVIDER` (both are passed through to
sessions) or chooses one of the provider's models for the agent. A given
model key whose model is `custom:<profile>` names one of the machine's custom
model profiles (any Anthropic- or OpenAI-compatible endpoint), which reads the
key from the variable it names; `JUNIE_LLM_PROVIDER` is then left unset, since
Junie runs no custom model while it names a provider. On Switch Cloud a
model key becomes such a profile (for Bedrock, a Bedrock proxy in
`$JUNIE_HOME/config.json`), pointed at the box's provider gateway with the
agent's gateway token, and `JUNIE_<PROVIDER>_API_KEY` and
`JUNIE_LLM_PROVIDER` are never set: with either, Junie's ACP sessions call
the model provider directly. With only such a
key (or `JUNIE_LITELLM_URL`), a sign-in check that finds no account reports
Junie as signed in, naming the variable; the key itself is tried the same way
when it is given or rechecked. Junie 26.9.7 publishes no `_auth/status_update`
at all, so its check reports the sign-in as unknown.

**Hermes** runs as `hermes acp`, which is a viewer of Hermes' gateway daemon
for its `HERMES_HOME`: it starts the daemon when none is running (the daemon
exits once idle), and the session runs in the daemon, with the MCP servers
sent in `session/new`. A daemon already running, such as the person's own
background service, is used as it is. The daemon loses a cancel the viewer has
not passed on yet, and runs the turn to its end, so stopping a session waits
up to 10 s for its cancelled turn to end before stopping the process
(`stopWaitsForCancelMs`). `HERMES_HOME` holds the install's
dependency environment as well as its config and credentials, so it is passed
through only as the machine sets it. Its ACP modes are edit-approval policies:
`default` (ask before every edit) for approval-required and auto mode,
`accept_edits` for auto-accept-edits and `dont_ask` for full access. No mode
changes which commands ask: Hermes asks, or has its own reviewer judge, only
the commands its patterns flag as dangerous (its `approvals.mode`), and runs
any other command unasked in every mode, so auto mode has no review to turn on
and is not offered. Hermes takes HTTP and SSE MCP servers without declaring them. A
tool call is titled with the tool's name, then `: ` and a preview of its
arguments; a tool on a server sent in `session/new` is named
`mcp__editor_<server>_<tag>__<tool>`, the tag 8 hex digits, and `delegate_task`
is shown as a subagent. Its ACP toolset leaves out its `clarify` question tool;
a person who adds it to `platform_toolsets.acp` gets its questions as form
elicitations, which the adapter answers. Its `initialize` always lists the `hermes-setup`
terminal method, and lists the configured provider beside it only when that
provider's credentials resolve, which is what its sign-in check reads; the key
is not tried, so a wrong one fails the first turn.
