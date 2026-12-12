# Providers

The supported provider IDs are `claude`, `codex`, `opencode`, `antigravity` and
`cursor`. Eleven more are experimental, offered only by a server that turns on
the `additional_agent_providers` feature flag: `deepseek-harness`, `pi`,
`copilot`, `kiro`, `mistral-vibe`, `goose`, `qwen`, `droid`, `cline`, `junie`
`hermes` and `muse`. Their flag is listed in `PROVIDER_FLAGS`
(`src/shared/core/providers/agent-provider-registry.ts`) and in switch-core's
`providers/registry.py`. Every session runs through its adapter in
`packages/agent-providers`.
Local and SSH locations use the same persistent SDK host.

## Source of truth

- `packages/agent-providers/src/` owns native SDK/protocol execution.
  `src/providers/registry.ts` (`PROVIDER_RUNTIMES`) is the list of providers the
  execution host runs, with each one's adapter, sign-in check, login command and
  env passthrough. ACP CLIs run on the generic adapter in `src/acp/`, with a
  hooks file each.
- `packages/plugins/src/agents/impl/<id>/` owns display metadata, CLI detection,
  installation, native skills, MCP configuration and launch profiles; the
  registration list is `plugin-registry.ts`.
- `src/shared/core/providers/agent-provider-registry.ts` is the catalogue built
  from both at startup. Unsupported stored IDs must fail explicitly.
- Adding a provider: [Add an agent provider](../../docs/add-an-agent-provider.md).
- `src/main/core/sdk-host/` handles deployment and the desktop host client.
- `packages/agent-providers/src/host/` owns persistent execution and recovery.

## Native transports

Claude uses the Claude Agent SDK; Codex uses app-server JSON-RPC; OpenCode uses
its HTTP/SSE SDK; Antigravity, Cursor, DeepSeek Harness, GitHub Copilot, Kiro,
Mistral Vibe, Goose, Qwen Code, Factory Droid, Cline, Junie and Hermes use ACP; Pi uses
its own RPC mode, with a Switch extension for MCP servers and approvals. The
transport table in `packages/agent-providers/README.md` gives each one's
command.
Cursor ACP is the native adapter transport. With the server's `grok_build` flag on, the
`cursor` provider is labelled Grok Build, since Cursor became Grok Build, and runs `grok agent
stdio` or Cursor's `agent acp` (`grokBuildEnabled` in `@switch-console/shared`: an agent
controller follows its server's status answers, Console the servers it is connected to); off,
it is Cursor's CLI as before. Native capability limits must be
reported explicitly rather than replaced with synthetic prompts.

## Changing providers

The plugin and runtime registrations must name the same providers; Console and
the agent controller refuse to start otherwise. The shared environment
allowlist is `packages/agent-providers/src/host/agent-env.ts`, plus each
runtime's `inheritEnv`, used by Console and the headless agent controller.
Keep MCP helpers shared when retained providers import them. Model catalogues
come from the provider on the execution host. Test both local and SSH setup;
credentials and native configuration belong to that host.

Run the affected package tests, workspace typechecks, and desktop lint. Follow
[SDK sessions](../../docs/sdk-sessions.md) for recovery and live-test constraints.
