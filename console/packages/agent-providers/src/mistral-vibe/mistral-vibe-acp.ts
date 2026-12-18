import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import { answerFormElicitations, FORM_ELICITATION_CAPABILITIES } from '../acp/elicitation';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';
import type { AcpSessionModes, AcpToolCall } from '../acp/protocol';
import type { RuntimeMode } from '../adapter';
import { cliVersionAtLeast } from '../cli-flag';
import { execProvider } from '../provider-process';
import {
  commandOutputs,
  lastLine,
  readiness,
  signInWith,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';

const MISTRAL_VIBE_LOGIN = 'vibe-acp --setup';

/**
 * Vibe's modes for each runtime mode, best first. They are permission
 * profiles: `ask` asks before every tool, `accept-edits` runs edits,
 * `smart-approve` has Vibe's own reviewer run the calls it rates safe and ask
 * for the rest, and `auto-approve` runs everything.
 */
const MODE_PREFERENCES: Record<RuntimeMode, readonly string[]> = {
  'full-access': ['auto-approve'],
  auto: ['smart-approve', 'accept-edits', 'ask'],
  'auto-accept-edits': ['accept-edits', 'ask'],
  'approval-required': ['ask'],
};

/**
 * The mode for `runtimeMode` among those the session advertised. Vibe ignores
 * a mode it does not offer without an error, and its config can hide any of
 * them (`enabled_agents`, `disabled_agents`), so a session that has to ask
 * before running tools and is offered no mode that asks is refused rather
 * than left in whatever mode Vibe starts in. Full access needs no mode: the
 * adapter approves every request a full-access session receives.
 */
export function mistralVibeSessionMode(
  runtimeMode: RuntimeMode,
  modes: AcpSessionModes | undefined
): string | undefined {
  const preferences = MODE_PREFERENCES[runtimeMode];
  const mode = preferences.find((id) => modes?.availableModes.some((offered) => offered.id === id));
  if (mode || runtimeMode === 'full-access') return mode;
  throw new Error(
    `Mistral Vibe offered none of the modes this session needs (${preferences.join(', ')}), so it could not be made to ask before running tools. Enable one in Vibe's config (enabled_agents, disabled_agents), or give the agent full access.`
  );
}

/**
 * Vibe's alias for an MCP server: `mcp_` and its name, with each character
 * other than a letter, digit, `_` or `$` replaced by `_`.
 */
const vibeMcpAlias = (server: string) => `mcp_${server.replace(/[^A-Za-z0-9_$]/gu, '_') || '_'}`;

/**
 * The alias in an MCP tool's name, `mcp_<alias>.<tool>`. A permission request
 * with no call to point to names the tool in place of a call id.
 */
function mcpAliasOf(toolCall: AcpToolCall): string | undefined {
  const name = toolCall._meta?.tool_name ?? toolCall.toolCallId;
  return typeof name === 'string' ? /^(mcp_[^.]+)\./.exec(name)?.[1] : undefined;
}

const VIBE_SIGN_IN = `${signInWith(MISTRAL_VIBE_LOGIN)} On Linux, keep the key in MISTRAL_API_KEY or $VIBE_HOME/.env, or sign in with VIBE_TOKEN_STORE=file set: sessions cannot reach the desktop keyring.`;

/** What signs Vibe in, by the `authState` its `_auth/status` names. */
const AUTHENTICATED_BY: Record<string, string> = {
  process_env: 'Signs in with the MISTRAL_API_KEY it was given.',
  // The active model is on a provider of Vibe's config other than Mistral, and
  // the key variable that provider names is set.
  unsupported_provider: "Runs on a model provider from Vibe's config, with its key.",
  auth_not_required: "Runs on a model provider from Vibe's config that needs no key.",
};

/**
 * Reads Vibe's `_auth/status` answer: `authenticated`, and since 3.2 where
 * the login comes from (`authState`: `process_env`, `signed_out`, …) and a
 * `configError` when its config cannot be read. Vibe itself reads the
 * environment, `.env` and the keyring, so its answer is the whole check. An
 * answer without `authenticated` is said so rather than read as either.
 */
export function parseVibeAuthStatus(answer: unknown): ProviderReadiness {
  const { authenticated, authState, configError } = (answer ?? {}) as Record<string, unknown>;
  if (typeof configError === 'string' && configError)
    return readiness('unknown', `Mistral Vibe can't read its configuration: ${configError}`);
  if (authenticated === true)
    return readiness(
      'authenticated',
      AUTHENTICATED_BY[String(authState)] ?? 'Signed in to Mistral Vibe.'
    );
  if (authenticated === false) return readiness('unauthenticated', VIBE_SIGN_IN);
  return readiness(
    'unknown',
    'Mistral Vibe did not say whether it is signed in as this check expects. It may be a version this check does not know.'
  );
}

const VIBE_TEST_PROMPT = 'Reply with the word OK and nothing else.';
const VIBE_TEST_PROMPT_TIMEOUT_MS = 60_000;
/** The line `vibe -p` exits 1 with when the provider refuses its key. */
const KEY_REFUSED = /Invalid API key|\b401\b|Unauthori[sz]ed/i;

/**
 * Vibe's own `vibe`, installed beside `vibe-acp` by every install of it. Only
 * the file name changes, so the directory keeps the separators it was given.
 */
export function vibeBesideAcp(binaryPath: string): string {
  return binaryPath.replace(/(^|[\\/])vibe-acp([^\\/]*)$/i, '$1vibe$2');
}

/**
 * Reads what `vibe -p … --output json` did: exit 0 and the conversation as a
 * JSON array once the model answered, or exit 1 with an `Error:` line, which
 * for a refused key names it and the variable it came from.
 */
export function parseVibeTestReply(
  answered: boolean,
  stdout: string,
  stderr: string,
  givenKey: boolean
): ProviderReadiness {
  const said = lastLine(stderr) || lastLine(stdout);
  if (answered) {
    try {
      const messages = JSON.parse(stdout) as Array<{ role?: unknown }>;
      if (Array.isArray(messages) && messages.some((message) => message.role === 'assistant'))
        return readiness('authenticated', 'Signed in, and answered a test prompt.');
    } catch {
      // Answered as this check does not expect: said so below.
    }
    return readiness(
      'unknown',
      'Mistral Vibe did not answer the test prompt as this check expects. It may be a version this check does not know.'
    );
  }
  if (KEY_REFUSED.test(said))
    return readiness(
      'unauthenticated',
      givenKey
        ? "Mistral didn't accept the API key it was given. Give it a valid Mistral API key."
        : `Mistral Vibe could not answer a test prompt (${said.replace(/^Error:\s*/u, '').slice(0, 200)}). ${VIBE_SIGN_IN}`
    );
  return readiness(
    'unknown',
    `Mistral Vibe could not answer a test prompt${said ? ` ("${said.slice(0, 200)}")` : ''}.`
  );
}

/**
 * Sends Vibe one short prompt with the login its check found, in an empty
 * folder of its own, and reads whether the model answered: `_auth/status`
 * takes a key in the environment as given, so a mistyped one reads signed in
 * until a turn fails. It costs a request, so it is for a login given or
 * rechecked, never a periodic check.
 */
export async function verifyVibeSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  const dir = await mkdtemp(join(tmpdir(), 'vibe-test-prompt-'));
  try {
    let stdout: string;
    let stderr: string;
    let answered = true;
    try {
      ({ stdout, stderr } = await execProvider(
        vibeBesideAcp(input.binaryPath),
        ['-p', VIBE_TEST_PROMPT, '--max-turns', '1', '--output', 'json', '--workdir', dir],
        {
          cwd: dir,
          // Not kept as a session, which Vibe would list beside the person's own.
          env: { ...vibeEnvironment(input.env), VIBE_SESSION_LOGGING: '{"enabled":false}' },
          timeout: VIBE_TEST_PROMPT_TIMEOUT_MS,
          maxBuffer: 4 * 1024 * 1024,
        }
      ));
    } catch (error) {
      answered = false;
      ({ stdout, stderr } = commandOutputs(error));
    }
    return parseVibeTestReply(answered, stdout, stderr, Boolean(input.env.MISTRAL_API_KEY?.trim()));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

/**
 * The environment every Vibe process runs with, sessions and checks alike.
 * Without the keyring bus, which sessions are never given, so a check does not
 * read a key in the desktop keyring that no session can; with Vibe's telemetry
 * off (`enable_telemetry`); and on Linux with its sign-in tokens in a file
 * under `$VIBE_HOME` (`VIBE_TOKEN_STORE=file`) unless the machine names a
 * store, since a keyring store is one no session there can reach.
 */
export function vibeEnvironment(env: Record<string, string>): Record<string, string> {
  return {
    ...Object.fromEntries(
      Object.entries(env).filter(([name]) => name !== 'DBUS_SESSION_BUS_ADDRESS')
    ),
    VIBE_ENABLE_TELEMETRY: 'false',
    ...(process.platform === 'linux' && !env.VIBE_TOKEN_STORE ? { VIBE_TOKEN_STORE: 'file' } : {}),
  };
}

/**
 * `VIBE_SKILL_PATHS` with the session's skills folder added: Vibe reads any
 * setting from a `VIBE_` variable, `skill_paths` as a JSON list of folders
 * of skills, and adds it to the person's own list. A list the machine
 * already names is kept.
 */
function vibeSkillPaths(configured: string | undefined, skillsDir: string): string {
  let paths: unknown = [];
  try {
    paths = configured ? JSON.parse(configured) : [];
  } catch {
    paths = [];
  }
  const kept = Array.isArray(paths) ? paths.filter((path) => typeof path === 'string') : [];
  return JSON.stringify([...kept, skillsDir]);
}

/** Mistral Vibe's `vibe-acp`. */
export const mistralVibeAcp: AcpProviderHooks = {
  provider: 'mistral-vibe',
  label: 'Mistral Vibe',
  defaultBinary: 'vibe-acp',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: true,
  },
  launch: ({ binaryPath, env, skillsDir }) => ({
    command: binaryPath,
    args: [],
    env: {
      ...vibeEnvironment(env),
      ...(skillsDir ? { VIBE_SKILL_PATHS: vibeSkillPaths(env.VIBE_SKILL_PATHS, skillsDir) } : {}),
    },
  }),
  nativeSkillsDir: true,
  // `VIBE_SKILL_PATHS` from 3.1.3 (its changelog's `VIBE_*` settings and
  // `skill_paths`); an older Vibe gets the list.
  nativeSkillsDirUsable: (env, binaryPath) =>
    cliVersionAtLeast(binaryPath, ['--version'], '3.1.3', vibeEnvironment(env)),
  loginCommand: MISTRAL_VIBE_LOGIN,
  terminalLogin: true,
  // Vibe's `enable_update_checks` and `enable_auto_update`, through its
  // `VIBE_` settings variables.
  selfUpdateOffEnv: { VIBE_ENABLE_UPDATE_CHECKS: 'false', VIBE_ENABLE_AUTO_UPDATE: 'false' },
  // Where Vibe keeps its `.env` key, its config and the sessions it resumes,
  // and where it keeps sign-in tokens.
  inheritEnv: ['VIBE_HOME', 'VIBE_TOKEN_STORE'],
  // `authMethods` offers browser sign-in whether or not a key is saved, and
  // `authenticate` would open the browser. `_auth/status` is Vibe's read-only
  // answer, covering a key in the environment, in `.env` or in the keyring.
  checkSignIn: async ({ handshake, request }) => {
    await handshake();
    return parseVibeAuthStatus(await request<unknown>('_auth/status', {}));
  },
  verifySignIn: verifyVibeSignIn,
  // vibe-acp 3.1 takes HTTP MCP servers without declaring `mcpCapabilities.http`.
  mcpCapabilities: { http: true },
  sessionMode: mistralVibeSessionMode,
  // Vibe normalises the server name in an alias, and gives servers whose names
  // normalise alike suffixed aliases instead, so an alias maps back only to the
  // one registered server it names: a call it cannot place asks a person.
  mcpServerOf: (toolCall, mcpServerNames) => {
    const alias = mcpAliasOf(toolCall);
    if (!alias) return undefined;
    const servers = [...mcpServerNames].filter((server) => vibeMcpAlias(server) === alias);
    return servers.length === 1 ? servers[0] : undefined;
  },
  itemType: (toolCall) =>
    toolCall._meta?.effect_kind === 'subagent'
      ? 'subagent'
      : mcpAliasOf(toolCall)
        ? 'mcp_tool_call'
        : undefined,
  // Vibe offers its `ask_user_question` tool only to a client that answers
  // form elicitations. Each question is a field whose title is its header and
  // whose description is the question.
  clientCapabilities: FORM_ELICITATION_CAPABILITIES,
  extensions: answerFormElicitations,
};

export function createMistralVibeAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(mistralVibeAcp, options);
}
