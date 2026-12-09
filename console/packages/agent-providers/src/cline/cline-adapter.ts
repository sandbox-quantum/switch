import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpLaunch, AcpLaunchInput, AcpProviderHooks } from '../acp/hooks';
import type { AcpToolCall } from '../acp/protocol';
import type { McpServerSpec } from '../adapter';
import { execProvider } from '../provider-process';
import {
  commandOutputs,
  lastLine,
  readiness,
  signInWith,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';

const CLINE_LOGIN = 'cline auth';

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
  if (text === undefined) return readiness('unauthenticated', signInWith(CLINE_LOGIN));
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
    : readiness('unauthenticated', signInWith(CLINE_LOGIN));
}

/**
 * The provider Cline's ACP mode runs on with `CLINE_API_KEY` set: the one
 * `CLINE_PROVIDER` names (Bedrock, say, signing in with the AWS credentials
 * it is passed, the key then only a placeholder), else Cline's own.
 */
export function clineEnvProvider(env: Record<string, string>): string {
  return env.CLINE_PROVIDER?.trim() || 'cline';
}

const CLINE_TEST_PROMPT = 'Reply with the word OK and nothing else.';
const CLINE_TEST_PROMPT_TIMEOUT_S = 40;

/**
 * Reads what `cline --json <prompt>` printed: one JSON event per line, ending
 * in a `run_result`. A refusal of the sign-in is an `error` event of class
 * `auth`; any other failure is not taken for a sign-out.
 */
export function parseClineTestReply(stdout: string, stderr: string): ProviderReadiness {
  const events = stdout.split('\n').flatMap((line): Record<string, unknown>[] => {
    if (!line.trim().startsWith('{')) return [];
    try {
      return [JSON.parse(line) as Record<string, unknown>];
    } catch {
      return [];
    }
  });
  const refused = events
    .map((event) => event.event as { type?: unknown; errorClass?: unknown; error?: unknown })
    .find((event) => event?.type === 'error' && event.errorClass === 'auth');
  if (refused) {
    const said = String((refused.error as { message?: unknown } | undefined)?.message ?? '');
    return readiness(
      'unauthenticated',
      `Cline could not answer a test prompt: ${said.replace(/\s*\(Request ID: [^)]*\)/, '').slice(0, 300)}`
    );
  }
  const result = events.find((event) => event.type === 'run_result');
  if (result?.finishReason === 'completed')
    return readiness('authenticated', 'Signed in, and answered a test prompt.');
  const said = typeof result?.text === 'string' ? result.text : lastLine(stderr);
  if (!result)
    return readiness(
      'unknown',
      `Cline did not answer the test prompt as this check expects${said ? ` ("${said.slice(0, 200)}")` : ''}. It may be a version this check does not know.`
    );
  return readiness(
    'unknown',
    `Cline could not answer a test prompt${said ? ` ("${said.slice(0, 200)}")` : ''}.`
  );
}

/**
 * Sends Cline one short prompt with the sign-in its ACP mode would use, in
 * act mode with nothing approved by itself, and reads whether it answered.
 * It runs in this process rather than through Cline's background hub, which
 * would outlive it, and with no update. It costs a request, so it is for a
 * login given or rechecked, never a periodic check.
 */
export async function verifyClineSignIn(
  input: SignInCheckInput
): Promise<ProviderReadiness | null> {
  let provider: string | null = input.env.CLINE_API_KEY?.trim()
    ? clineEnvProvider(input.env)
    : null;
  if (!provider) {
    const text = await readFile(clineProviderSettingsPath(input.env), 'utf8').catch(() => null);
    provider = text === null ? null : (clineAcpSignIn(text)?.[0] ?? null);
  }
  // Nothing ACP would sign in with: the check already said so.
  if (!provider) return null;
  const dir = await mkdtemp(join(tmpdir(), 'cline-test-prompt-'));
  try {
    let stdout: string;
    let stderr: string;
    try {
      ({ stdout, stderr } = await execProvider(
        input.binaryPath,
        [
          '--json',
          '--auto-approve',
          'false',
          '--timeout',
          String(CLINE_TEST_PROMPT_TIMEOUT_S),
          '--provider',
          provider,
          ...(input.env.CLINE_API_KEY?.trim() && input.env.CLINE_MODEL?.trim()
            ? ['--model', input.env.CLINE_MODEL.trim()]
            : []),
          '--cwd',
          dir,
          CLINE_TEST_PROMPT,
        ],
        {
          cwd: dir,
          env: { ...input.env, CLINE_SESSION_BACKEND_MODE: 'local', CLINE_NO_AUTO_UPDATE: '1' },
          timeout: (CLINE_TEST_PROMPT_TIMEOUT_S + 5) * 1000,
          maxBuffer: 4 * 1024 * 1024,
        }
      ));
    } catch (error) {
      ({ stdout, stderr } = commandOutputs(error));
    }
    return parseClineTestReply(stdout, stderr);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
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
 * `cline --acp` runs its sessions in a hub daemon that outlives it, and the
 * daemon reads `CLINE_MCP_SETTINGS_PATH` once, when it starts. Every session
 * sharing one daemon would get the first session's servers, so each gets a
 * daemon of its own (`CLINE_HUB_DISCOVERY_PATH`), stopped with the session.
 */
export async function clineLaunch({
  binaryPath,
  env,
  mcpServers = {},
}: AcpLaunchInput): Promise<AcpLaunch> {
  const dir = await mkdtemp(join(tmpdir(), 'switch-cline-'));
  const settings = join(dir, 'cline_mcp_settings.json');
  const hub = join(dir, 'hub.json');
  try {
    await writeFile(settings, JSON.stringify(clineMcpSettings(mcpServers, env)), { mode: 0o600 });
  } catch (error) {
    await rm(dir, { recursive: true, force: true });
    throw error;
  }
  const launchEnv = { ...env, CLINE_MCP_SETTINGS_PATH: settings, CLINE_HUB_DISCOVERY_PATH: hub };
  return {
    command: binaryPath,
    args: ['--acp'],
    env: launchEnv,
    cleanup: async () => {
      try {
        // Always ask: a daemon killed before it wrote its discovery file is
        // still running, and "no hub" is the answer when there is nothing to stop.
        await execProvider(binaryPath, ['hub', 'stop'], { env: launchEnv, timeout: 30_000 });
      } catch {
        // Nothing to stop, or `cline` could not be run: either way the
        // directory below still goes.
      } finally {
        await rm(dir, { recursive: true, force: true });
      }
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
  loginCommand: CLINE_LOGIN,
  terminalLogin: true,
  selfUpdateOffEnv: { CLINE_NO_AUTO_UPDATE: '1' },
  // With `CLINE_API_KEY` set, `CLINE_PROVIDER` and `CLINE_MODEL` pick the
  // provider and default model Cline's ACP mode uses (Bedrock, say, which
  // then signs in with the AWS credentials every provider is passed).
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
          : `Runs on ${clineEnvProvider(env)} (CLINE_PROVIDER), with that provider's own key or credentials; Recheck tries them with one request.`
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
  itemType: (toolCall) => (clineToolName(toolCall) === 'spawn_agent' ? 'subagent' : undefined),
  toolKind: (toolCall) => CLINE_TOOL_KINDS.get(clineToolName(toolCall)),
};

export function createClineAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(clineAcp, options);
}
