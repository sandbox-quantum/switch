import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  acpInitialize,
  createAcpAdapter,
  readSkillToolTitle,
  type AcpAdapter,
} from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpLaunch, AcpLaunchInput, AcpProviderHooks } from '../acp/hooks';
import {
  modelConfigOption,
  type AcpConfigOption,
  type AcpSessionResult,
  type AcpToolCall,
} from '../acp/protocol';
import type { McpServerSpec } from '../adapter';
import {
  loginWontHelp,
  readiness,
  SIGNED_OUT_ERROR,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';
import { JsonRpcError, noopLogger, StdioJsonRpcClient } from '../transport/stdio-json-rpc';
import { CLINE_GATEWAY_SETTINGS, writeClineGatewaySettings } from './gateway-settings';

const CLINE_LOGIN = 'cline auth';

/**
 * What to do about a signed-out Cline. `cline auth` helps only for a Cline
 * account, ClinePass or ChatGPT: a key it saves for another provider is not
 * used over ACP, so that is given to Cline as a key instead.
 */
const CLINE_SIGNED_OUT = `Run ${CLINE_LOGIN} on this device to sign in with a Cline account, or give Cline a key: a Cline API key, or a model provider's key.`;

/**
 * The sign-ins Cline's ACP mode accepts, in the order it restores them. A key
 * saved for any other provider (`cline auth anthropic`, say) is not used over
 * ACP, so it does not count as signed in here.
 */
const ACP_SIGN_INS = [
  ['cline', 'a Cline account'],
  ['cline-pass', 'ClinePass'],
  ['openai-codex', 'a ChatGPT subscription'],
] as const;

/** Where Cline keeps its saved sign-ins, following the variables Cline itself reads. */
export function clineProviderSettingsPath(env: Record<string, string>): string {
  const explicit = env.CLINE_PROVIDER_SETTINGS_PATH?.trim();
  if (explicit) return explicit;
  const dataDir =
    env.CLINE_DATA_DIR?.trim() ||
    join(env.CLINE_DIR?.trim() || join(env.HOME || homedir(), '.cline'), 'data');
  return join(dataDir, 'settings', 'providers.json');
}

interface SavedSettings {
  apiKey?: unknown;
  auth?: { accessToken?: unknown; apiKey?: unknown };
}

const present = (value: unknown) => typeof value === 'string' && value.trim() !== '';

/**
 * The provider of the sign-in Cline's ACP mode restores from `providers.json`
 * (`text`), or null when it holds none. Throws when the file is not JSON.
 */
export function clineAcpSignIn(text: string): (typeof ACP_SIGN_INS)[number] | null {
  const providers =
    (JSON.parse(text) as { providers?: Record<string, { settings?: SavedSettings } | undefined> })
      .providers ?? {};
  return (
    ACP_SIGN_INS.find(([id]) => {
      const settings = providers[id]?.settings;
      return (
        settings !== undefined &&
        (present(settings.auth?.accessToken) ||
          present(settings.apiKey) ||
          present(settings.auth?.apiKey))
      );
    }) ?? null
  );
}

/** The sign-in Cline's `providers.json` holds; `text` is undefined when there is no such file. */
export function parseClineSignIn(text: string | undefined, path: string): ProviderReadiness {
  if (text === undefined) return readiness('unauthenticated', CLINE_SIGNED_OUT);
  let signIn: (typeof ACP_SIGN_INS)[number] | null;
  try {
    signIn = clineAcpSignIn(text);
  } catch (error) {
    return readiness(
      'unknown',
      `Could not read Cline's saved sign-in at ${path}: ${String(error)}`
    );
  }
  return signIn
    ? readiness('authenticated', `Signed in to Cline with ${signIn[1]}.`)
    : readiness('unauthenticated', CLINE_SIGNED_OUT);
}

/**
 * The provider Cline's ACP mode runs on with `CLINE_API_KEY` set: the one
 * `CLINE_PROVIDER` names, which then takes that key as its own (a Bedrock API
 * key for Bedrock, say), else Cline's own. Saved Bedrock settings that say
 * `"authentication": "iam"` make Bedrock use the AWS credentials it is passed
 * instead, the key then only a placeholder.
 */
export function clineEnvProvider(env: Record<string, string>): string {
  return env.CLINE_PROVIDER?.trim() || 'cline';
}

const CLINE_TEST_PROMPT = 'Reply with the word OK and nothing else.';
const CLINE_TEST_PROMPT_TIMEOUT_S = 60;

/** What Cline's ACP mode answered a test prompt, step by step, as `verifyClineSignIn` asks it. */
export interface ClineTestExchange {
  /** `session/new`'s answer. */
  session?: AcpSessionResult;
  /**
   * The answer to selecting the login's model, where the session started on
   * another: `session/set_config_option`'s, or `session/set_model`'s (none).
   */
  selected?: { configOptions?: AcpConfigOption[] };
  /** `session/prompt`'s answer. */
  prompt?: { stopReason?: unknown };
  /** What failed, at whichever step: Cline's own error, or the process going away. */
  error?: unknown;
}

/**
 * How Cline 3.0.76 words a model provider refusing the key it was sent. It
 * passes some refusals on as "Authentication required" (Bedrock's
 * `Forbidden`, Cline's own `Unauthorized`), but others as an internal error
 * with the provider's own words (Anthropic's `invalid x-api-key`, OpenAI's
 * `Incorrect API key provided`).
 */
const KEY_REFUSED =
  /invalid x-api-key|incorrect api key|invalid api key|api key not valid|unauthori[sz]ed|forbidden|permission denied|access denied|\b40[13]\b/i;

/** The model a launch names for Cline (`CLINE_MODEL`, from a model provider login), if any. */
export function clineLaunchModel(env: Record<string, string>): string | undefined {
  return env.CLINE_MODEL?.trim() || undefined;
}

/**
 * The model the session would run on when it is not the one the login names.
 * Cline's ACP mode starts on `CLINE_MODEL` only when it lists that model for
 * the provider, and otherwise on the provider's default without a word; a
 * model then selected over ACP it takes as given, and says so in its answer.
 */
export function clineModelInstead(
  exchange: Pick<ClineTestExchange, 'session' | 'selected'>,
  model: string | undefined
): string | null {
  if (!model) return null;
  const current = exchange.selected
    ? exchange.selected.configOptions
      ? modelConfigOption(exchange.selected.configOptions)?.currentValue
      : model
    : (modelConfigOption(exchange.session?.configOptions ?? [])?.currentValue ??
      exchange.session?.models?.currentModelId);
  return current && current !== model ? current : null;
}

/** What a test prompt over Cline's ACP mode (`ClineTestExchange`) says about its sign-in. */
export function clineTestReadiness(
  exchange: ClineTestExchange,
  model?: string,
  provider = 'its provider'
): ProviderReadiness {
  const instead = clineModelInstead(exchange, model);
  if (instead)
    return loginWontHelp(
      readiness(
        'unconfigured',
        `Cline doesn't run ${model} for ${provider}: it would use ${instead} instead, so this login isn't used. Give it a model Cline lists for ${provider}.`
      )
    );
  if (exchange.error !== undefined) {
    const error = exchange.error;
    const said = (error instanceof Error ? error.message : String(error))
      .replace(/\s*\(Request ID: [^)]*\)/, '')
      .slice(0, 300);
    const refused =
      error instanceof JsonRpcError &&
      (error.code === ACP_AUTH_REQUIRED || SIGNED_OUT_ERROR.test(said) || KEY_REFUSED.test(said));
    return refused
      ? readiness('unauthenticated', `Cline could not answer a test prompt: ${said}`)
      : readiness('unknown', `Cline did not answer a test prompt: ${said}`);
  }
  const stopReason = exchange.prompt?.stopReason;
  if (stopReason === 'end_turn')
    return readiness('authenticated', 'Signed in, and answered a test prompt.');
  if (typeof stopReason === 'string')
    return readiness('unknown', `Cline stopped the test prompt (${stopReason}).`);
  return readiness(
    'unknown',
    'Cline did not answer the test prompt as this check expects. It may be a version this check does not know.'
  );
}

/** ACP's "authentication required" error code, which Cline answers a refused sign-in with. */
const ACP_AUTH_REQUIRED = -32000;

/**
 * Sends Cline one short prompt over its ACP mode, as an agent's session
 * would: the same sign-in, provider and model, in act mode with nothing
 * approved by itself, and reads whether it answered. A model the login names
 * that Cline does not list is selected as a session selects it; one Cline
 * still would not run is caught before any prompt is sent. It runs in
 * this process (`CLINE_SESSION_BACKEND_MODE=local`), with its session kept
 * in a folder of its own and removed after, and with no update. It costs a
 * request, so it is for a login given or rechecked, never a periodic check.
 */
export async function verifyClineSignIn(
  input: SignInCheckInput
): Promise<ProviderReadiness | null> {
  const keyed = Boolean(input.env.CLINE_API_KEY?.trim());
  if (!keyed) {
    const text = await readFile(clineProviderSettingsPath(input.env), 'utf8').catch(() => null);
    // Nothing ACP would sign in with: the check already said so.
    if (text === null || !clineAcpSignIn(text)) return null;
  }
  const model = keyed ? clineLaunchModel(input.env) : undefined;
  const dir = await mkdtemp(join(tmpdir(), 'cline-test-prompt-'));
  const exchange: ClineTestExchange = {};
  let client: StdioJsonRpcClient | undefined;
  let cleanup: (() => Promise<void>) | undefined;
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    void client?.dispose().catch(() => {});
  }, CLINE_TEST_PROMPT_TIMEOUT_S * 1000);
  try {
    const { cleanup: tidy, ...launch } = await clineLaunch({
      binaryPath: input.binaryPath,
      cwd: dir,
      env: {
        ...input.env,
        CLINE_NO_AUTO_UPDATE: '1',
        CLINE_SESSION_DATA_DIR: join(dir, 'sessions'),
        CLINE_DB_DATA_DIR: join(dir, 'db'),
      },
    });
    cleanup = tidy;
    const connection = new StdioJsonRpcClient({
      ...launch,
      cwd: dir,
      logger: noopLogger,
      onExit: () => {},
    });
    client = connection;
    // A prompt that asks for nothing should run no tool; if it tries one, it is refused.
    connection.onServerRequest('session/request_permission', async () => ({
      outcome: { outcome: 'cancelled' },
    }));
    await acpInitialize(connection, clineAcp);
    const session = await connection.request<AcpSessionResult>('session/new', {
      cwd: dir,
      mcpServers: [],
    });
    exchange.session = session;
    // As an agent's session selects it (`launchModel`).
    if (clineModelInstead(exchange, model))
      exchange.selected = modelConfigOption(session.configOptions ?? [])
        ? await connection.request<{ configOptions?: AcpConfigOption[] }>(
            'session/set_config_option',
            { sessionId: session.sessionId, configId: 'model', value: model }
          )
        : await connection
            .request('session/set_model', { sessionId: session.sessionId, modelId: model })
            .then(() => ({}));
    if (!clineModelInstead(exchange, model))
      exchange.prompt = await connection.request<{ stopReason?: unknown }>('session/prompt', {
        sessionId: exchange.session.sessionId,
        prompt: [{ type: 'text', text: CLINE_TEST_PROMPT }],
      });
  } catch (error) {
    exchange.error = timedOut
      ? new Error(`no answer within ${CLINE_TEST_PROMPT_TIMEOUT_S} seconds`)
      : error;
  } finally {
    clearTimeout(timer);
    await client?.dispose().catch(() => {});
    await cleanup?.().catch(() => {});
    await rm(dir, { recursive: true, force: true });
  }
  return clineTestReadiness(exchange, model, keyed ? clineEnvProvider(input.env) : undefined);
}

/**
 * The session's MCP servers in the shape of Cline's `cline_mcp_settings.json`.
 * On Windows Cline starts a stdio server through the shell, so a command or
 * argument with a space in it (`C:\Program Files\nodejs\node.exe`) is quoted.
 */
export function clineMcpSettings(
  servers: Record<string, McpServerSpec>,
  env: Record<string, string>,
  platform: NodeJS.Platform = process.platform
): { mcpServers: Record<string, Record<string, unknown>> } {
  const part = (value: string) =>
    platform === 'win32' && /\s/.test(value) && !value.includes('"') ? `"${value}"` : value;
  return {
    mcpServers: Object.fromEntries(
      Object.entries(servers).map(([name, server]) => [
        name,
        server.transport === 'stdio'
          ? {
              type: 'stdio',
              command: part(server.command),
              args: server.args.map(part),
              env: {
                ...Object.fromEntries(
                  (server.envVars ?? [])
                    .filter((key) => env[key] !== undefined)
                    .map((key) => [key, env[key]])
                ),
                ...server.env,
              },
            }
          : { type: 'streamableHttp', url: server.url, headers: server.headers ?? {} },
      ])
    ),
  };
}

/**
 * `cline --acp`, with the session's MCP servers in a settings file of its own.
 * Cline's ACP mode does not use the servers sent in `session/new`; it reads
 * `CLINE_MCP_SETTINGS_PATH`. The file holds the servers' bearer tokens, so it
 * is private to this user and removed when the process exits. Pointing Cline
 * at it leaves the person's own MCP settings and sign-ins untouched.
 *
 * Its sessions run in this process (`CLINE_SESSION_BACKEND_MODE=local`).
 * Otherwise `cline --acp` starts a hub daemon that outlives it, reads
 * `CLINE_MCP_SETTINGS_PATH` only when it starts, and keeps running after a
 * single prompt.
 */
export async function clineLaunch({
  binaryPath,
  env,
  mcpServers = {},
}: AcpLaunchInput): Promise<AcpLaunch> {
  const dir = await mkdtemp(join(tmpdir(), 'switch-cline-'));
  const settings = join(dir, 'cline_mcp_settings.json');
  let providerSettings: Record<string, string>;
  try {
    await writeFile(settings, JSON.stringify(clineMcpSettings(mcpServers, env)), { mode: 0o600 });
    // A model provider login a Switch Cloud box's gateway fronts: its endpoint.
    providerSettings = await writeClineGatewaySettings(dir, env);
  } catch (error) {
    await rm(dir, { recursive: true, force: true });
    throw error;
  }
  const { [CLINE_GATEWAY_SETTINGS]: _gateway, ...rest } = env;
  return {
    command: binaryPath,
    args: ['--acp'],
    env: {
      ...rest,
      ...providerSettings,
      CLINE_MCP_SETTINGS_PATH: settings,
      CLINE_SESSION_BACKEND_MODE: 'local',
    },
    cleanup: async () => {
      await rm(dir, { recursive: true, force: true });
    },
  };
}

/** The ACP kind of Cline's own tools, which it reports as `other`. */
const CLINE_TOOL_KINDS = new Map([
  ['run_commands', 'execute'],
  ['editor', 'edit'],
  ['apply_patch', 'edit'],
]);

/** Cline titles a tool call `<tool>` or `<tool>: <summary of its input>`. */
function clineToolName(toolCall: AcpToolCall): string {
  return toolCall.title?.split(':', 1)[0]?.trim() ?? '';
}

/** Cline names an MCP tool `<server>__<tool>`. */
export function clineMcpServerOf(toolCall: AcpToolCall): string | undefined {
  const name = clineToolName(toolCall);
  const end = name.indexOf('__');
  return end > 0 ? name.slice(0, end) : undefined;
}

/**
 * An MCP tool call's title without the input Cline puts after it
 * (`switch__post_message: {"body":"56"}`): `server.tool`, as Codex titles one,
 * or `read_skill: <skill>` for a skill read. The input stays in the call's
 * detail. Undefined for Cline's own tools, whose summary reads as words.
 */
export function clineToolTitle(toolCall: AcpToolCall): string | undefined {
  const name = clineToolName(toolCall);
  const server = clineMcpServerOf(toolCall);
  if (server === undefined) return undefined;
  const tool = name.slice(server.length + 2);
  if (tool === 'read_skill')
    return readSkillToolTitle({ ...toolCall, title: name }) ?? `${server}.${tool}`;
  return `${server}.${tool}`;
}

/** Cline CLI's `cline --acp`. */
export const clineAcp: AcpProviderHooks = {
  provider: 'cline',
  label: 'Cline CLI',
  defaultBinary: 'cline',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: clineLaunch,
  mcpServersAtLaunch: true,
  // Cline's ACP mode starts on `CLINE_MODEL` only when its catalogue lists it
  // for the provider, and otherwise on the provider's default without a word;
  // a model selected over ACP it takes as given, as every other CLI takes the
  // login's model (checked with Cline 3.0.76).
  launchModel: clineLaunchModel,
  loginCommand: CLINE_LOGIN,
  terminalLogin: true,
  selfUpdateOffEnv: { CLINE_NO_AUTO_UPDATE: '1' },
  // With `CLINE_API_KEY` set, `CLINE_PROVIDER` and `CLINE_MODEL` pick the
  // provider and default model Cline's ACP mode uses, the key being that
  // provider's (a model-key login gives all three).
  inheritEnv: [
    'CLINE_API_KEY',
    'CLINE_PROVIDER',
    'CLINE_MODEL',
    'CLINE_DIR',
    'CLINE_DATA_DIR',
    'CLINE_PROVIDER_SETTINGS_PATH',
  ],
  // Reads the sign-in Cline saved rather than asking the agent: its
  // `initialize` lists every sign-in method whether or not one is in use, and
  // `authenticate` would start a browser sign-in when none is saved.
  checkSignIn: async ({ env }) => {
    if (env.CLINE_API_KEY?.trim())
      return readiness(
        'authenticated',
        clineEnvProvider(env) === 'cline'
          ? 'Signs in with the Cline API key it was given.'
          : `Runs on ${clineEnvProvider(env)} (CLINE_PROVIDER) with the key in CLINE_API_KEY, or the cloud credentials its saved settings name; Recheck tries them with one request.`
      );
    const path = clineProviderSettingsPath(env);
    let text: string | undefined;
    try {
      text = await readFile(path, 'utf8');
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
    }
    return parseClineSignIn(text, path);
  },
  // A key or saved sign-in is taken as given: a login given or rechecked is
  // tried with a prompt.
  verifySignIn: verifyClineSignIn,
  // No `authMethodId`: a saved sign-in is restored by Cline itself when a
  // session starts, and without one `authenticate` would open a browser that
  // a host cannot finish. A signed-out Cline fails the session start instead.
  // Plan and act are Cline's workflows, not permission levels: Switch's
  // runtime mode is applied to its permission requests.
  sessionMode: () => 'act',
  mcpServerOf: clineMcpServerOf,
  toolTitle: clineToolTitle,
  itemType: (toolCall) => (clineToolName(toolCall) === 'spawn_agent' ? 'subagent' : undefined),
  toolKind: (toolCall) => CLINE_TOOL_KINDS.get(clineToolName(toolCall)),
};

export function createClineAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(clineAcp, options);
}
