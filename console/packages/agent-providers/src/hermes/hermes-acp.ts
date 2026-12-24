import { homedir } from 'node:os';
import { join } from 'node:path';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import { answerFormElicitations, FORM_ELICITATION_CAPABILITIES } from '../acp/elicitation';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';
import type { AcpInitializeResult, AcpSessionModes, AcpToolCall } from '../acp/protocol';
import type { RuntimeMode } from '../adapter';
import { optionalText } from '../host/provider-home';
import { readiness, signInWith, type ProviderReadiness } from '../readiness';
import { HERMES_PROFILE, hermesProfileName, prepareHermesProfile } from './login-profile';

/**
 * Hermes' provider and model picker, which signs it in to a model provider
 * (an API key, an OAuth login such as Nous Portal, or a local endpoint).
 * `hermes acp --setup`, the terminal auth method it advertises, runs the same
 * picker.
 */
export const HERMES_LOGIN = 'hermes model';

/** The auth method Hermes always advertises, whether or not a provider is set up. */
export const HERMES_SETUP_METHOD = 'hermes-setup';

/**
 * Whether Hermes has a model provider to run on, from the auth methods its
 * `initialize` lists. Hermes resolves its configured provider as it answers,
 * and lists that provider's id beside `hermes-setup` only when the provider's
 * credentials resolve (a key in the environment, `.env` or `auth.json`, or a
 * local endpoint). It does not try the key, so a wrong one is found at the
 * first turn.
 */
export function hermesReadiness(agent: AcpInitializeResult): ProviderReadiness {
  const provider = agent.authMethods?.find((method) => method.id !== HERMES_SETUP_METHOD)?.id;
  return provider
    ? readiness(
        'authenticated',
        `Hermes runs on its configured ${provider} provider; the credentials are checked at the first turn.`
      )
    : readiness(
        'unauthenticated',
        `${signInWith(HERMES_LOGIN)} Hermes has no model provider with credentials set up.`
      );
}

/** Hermes' home: HERMES_HOME, else `~/.hermes`. */
function hermesHome(env: Record<string, string>): string {
  return env.HERMES_HOME?.trim() || join(env.HOME || homedir(), '.hermes');
}

/** Whether a process `pid` runs: one this user may not signal still runs. */
function processRuns(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === 'EPERM';
  }
}

/**
 * The process id of the gateway already running for `home`, from the record
 * it keeps there while it runs (`gateway.pid`: JSON naming its `pid`, or a
 * bare number from an older Hermes), or null when none runs.
 */
export async function runningHermesGateway(
  home: string,
  runs: (pid: number) => boolean = processRuns
): Promise<number | null> {
  const text = (await optionalText(join(home, 'gateway.pid')))?.trim();
  if (!text) return null;
  let pid: unknown = Number(text);
  if (!Number.isInteger(pid)) {
    try {
      pid = (JSON.parse(text) as { pid?: unknown } | null)?.pid;
    } catch {
      return null;
    }
  }
  return typeof pid === 'number' && Number.isInteger(pid) && pid > 0 && runs(pid) ? pid : null;
}

/**
 * The sign-in a session's turns run on. `hermes acp` is a viewer: it lists
 * the provider whose credentials resolve in its own environment
 * (`hermesReadiness`), but every turn runs in Hermes' gateway for the home.
 * The viewer starts that gateway with its own environment when none runs, so
 * the two then agree. One already running (started from a terminal, a login
 * service or an earlier session) keeps the environment it was started with:
 * an ACP session sends it none, and it never takes credentials from a
 * client (Hermes 1.0.0, `acp_adapter/gateway_server.py`,
 * `agent/session_client_env.py`). Its setup can't be read from here, so
 * the viewer's answer is then said to be the viewer's, and no provider in
 * the viewer is not taken as signed out.
 */
export function hermesSignIn(viewer: ProviderReadiness, gateway: number | null): ProviderReadiness {
  if (gateway === null) return viewer;
  if (viewer.status === 'authenticated')
    return readiness(
      'authenticated',
      `${viewer.message} Hermes' gateway is already running (process ${gateway}), so turns run on the provider setup it was started with, which may differ; if they fail, restart it where its provider is set up.`
    );
  return readiness(
    'unconfirmed',
    `No model provider's credentials resolve in this agent's environment, but Hermes' gateway is already running (process ${gateway}), and turns run on the setup it was started with, which this check can't read. If they fail, ${HERMES_LOGIN} on this device sets one up.`
  );
}

/**
 * Hermes' ACP modes are its edit-approval policies: `default` asks before
 * every edit, `accept_edits` allows edits in the workspace and temp dirs, and
 * `dont_ask` allows every edit but sensitive paths. None changes which
 * commands ask: Hermes asks only before the commands its own patterns flag
 * (or has its reviewer judge them, as its `approvals.mode` says), and runs any
 * other command unasked. Nothing reviews an edit, so auto mode asks before
 * edits as approval-required does.
 */
const HERMES_MODES: Record<RuntimeMode, string> = {
  'approval-required': 'default',
  auto: 'default',
  'auto-accept-edits': 'accept_edits',
  'full-access': 'dont_ask',
};

export function hermesSessionMode(
  runtimeMode: RuntimeMode,
  modes: AcpSessionModes | undefined
): string | undefined {
  const mode = HERMES_MODES[runtimeMode];
  if (modes?.availableModes.some((offered) => offered.id === mode)) return mode;
  // Full access needs no mode: the adapter approves every request it gets.
  if (runtimeMode === 'full-access') return undefined;
  throw new Error(
    `Hermes did not offer its ${mode} mode, so this session could not be made to ask before edits. It offers ${modes?.availableModes.map((offered) => offered.id).join(', ') || 'no modes'}.`
  );
}

/** A server name as Hermes puts it in a tool name: characters outside [A-Za-z0-9_] as `_`. */
const sanitized = (server: string) => server.replace(/[^A-Za-z0-9_]/g, '_');

/**
 * The server in the name Hermes gives a tool on an MCP server sent in
 * `session/new`: `mcp__editor_<server>_<tag>__<tool>`, the tag 8 hex digits
 * of the session's own.
 */
const EDITOR_MCP_TOOL = /^mcp__editor_(\w+?)_[0-9a-f]{8}__/;

/**
 * Hermes titles a tool call with the tool's name, then `: ` and a preview of
 * its arguments when it has one.
 */
const toolNameOf = (toolCall: AcpToolCall) => /^[^\s:]+/.exec(toolCall.title ?? '')?.[0];

/**
 * The registered MCP server a tool call runs on, from its tool name. Names
 * that differ only in the characters Hermes replaces map to more than one
 * server, so a call on one of them is not placed.
 */
export function hermesMcpServer(
  toolCall: AcpToolCall,
  mcpServerNames: ReadonlySet<string>
): string | undefined {
  const named = EDITOR_MCP_TOOL.exec(toolNameOf(toolCall) ?? '')?.[1];
  if (!named) return undefined;
  const servers = [...mcpServerNames].filter((server) => sanitized(server) === named);
  return servers.length === 1 ? servers[0] : undefined;
}

/** Hermes' `hermes acp`, a viewer of its gateway daemon, which starts the daemon when none is running. */
export const hermesAcp: AcpProviderHooks = {
  provider: 'hermes',
  label: 'Hermes Agent',
  defaultBinary: 'hermes',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    // Hermes' ACP toolset (`hermes-acp`) leaves out its `clarify` tool.
    userInput: false,
  },
  // A model provider's key given through Switch runs Hermes on a home of the
  // agent's own, written for each launch (`prepareHermesProfile`).
  launch: async ({ binaryPath, env }) => ({
    command: binaryPath,
    args: ['acp'],
    env: await prepareHermesProfile(env, binaryPath),
  }),
  agentEnvironment: (agentStateRoot) => ({ [HERMES_PROFILE]: hermesProfileName(agentStateRoot) }),
  loginCommand: HERMES_LOGIN,
  // Its config, credentials and sessions live in HERMES_HOME (default
  // ~/.hermes). The keys of providers outside the common set are passed too.
  inheritEnv: [
    'HERMES_HOME',
    'AI_GATEWAY_API_KEY',
    'DEEPSEEK_API_KEY',
    'GLM_API_KEY',
    'NVIDIA_API_KEY',
    'OLLAMA_API_KEY',
  ],
  // `initialize` lists the configured provider only when its credentials
  // resolve in the viewer, and the turns run in the gateway (`hermesSignIn`).
  // `authenticate` is never sent: `hermes-setup` opens the picker in a
  // terminal. Nothing here starts the gateway.
  checkSignIn: async ({ env, handshake }) =>
    hermesSignIn(hermesReadiness(await handshake()), await runningHermesGateway(hermesHome(env))),
  // Hermes 1.0 takes HTTP and SSE MCP servers in `session/new` without
  // declaring `mcpCapabilities`.
  mcpCapabilities: { http: true, sse: true },
  sessionMode: hermesSessionMode,
  mcpServerOf: hermesMcpServer,
  itemType: (toolCall) => {
    const name = toolNameOf(toolCall);
    if (name === 'delegate_task') return 'subagent';
    return name?.startsWith('mcp__') ? 'mcp_tool_call' : undefined;
  },
  // The turn runs in the gateway, which loses a cancel the viewer has not
  // passed on yet, and runs the turn to its end, if the viewer stops first.
  stopWaitsForCancelMs: 10_000,
  // Hermes asks its `clarify` questions as form elicitations when the client
  // answers them, for a person who adds `clarify` to `platform_toolsets.acp`.
  clientCapabilities: FORM_ELICITATION_CAPABILITIES,
  extensions: answerFormElicitations,
};

export function createHermesAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(hermesAcp, options);
}
