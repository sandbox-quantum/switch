import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks, AcpSessionContext } from '../acp/hooks';
import type { AcpInitializeResult, AcpPermissionRequest, AcpToolCall } from '../acp/protocol';
import { execProvider } from '../provider-process';
import {
  commandOutputs,
  lastLine,
  readiness,
  signInWith,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';

const KIRO_LOGIN = 'kiro-cli login';

export const KIRO_SIGN_IN = `${signInWith(KIRO_LOGIN)} On a machine without a browser, run kiro-cli login --use-device-flow, or give the agent a KIRO_API_KEY (paid Kiro plans only).`;

/**
 * The only auth method a signed-out `kiro-cli acp` advertises. With no login
 * and no `KIRO_API_KEY` the CLI answers `initialize` itself with this method
 * and refuses `session/new`, whichever agent engine is configured.
 */
export const KIRO_SIGNED_OUT_AUTH_METHOD = 'kiro-login';

/** What Kiro puts under `_meta.kiro` on a permission request or a tool call. */
export interface KiroMeta {
  toolId?: unknown;
  command?: unknown;
  kind?: unknown;
  serverName?: unknown;
  mcpTool?: { identity?: { serverName?: unknown } };
}

function kiroMeta(meta: unknown): KiroMeta | undefined {
  if (typeof meta !== 'object' || meta === null) return undefined;
  const kiro = (meta as { kiro?: unknown }).kiro;
  return typeof kiro === 'object' && kiro !== null ? (kiro as KiroMeta) : undefined;
}

const SIGNED_IN = 'Signed in to Kiro CLI.';
const SIGNED_IN_WITH_KEY =
  'Signs in with the Kiro API key it was given; Recheck tries it with Kiro.';

/**
 * A login stored on the machine wins over a KIRO_API_KEY (Kiro's headless
 * docs say to log out first): the key is not what the agents use.
 */
export const KIRO_KEY_UNUSED =
  'Signed in to Kiro CLI with the login stored on this device, which Kiro uses instead of the KIRO_API_KEY it was given. Run kiro-cli logout on this device to use the key.';
/** What Kiro prints beside `whoami` when a stored login wins over the key. */
const STORED_LOGIN_WINS = /stored login takes precedence/i;

/**
 * Reads `kiro-cli whoami --format json`. Signed out it prints
 * `{"account":null}` and exits 1; signed in it names the account type
 * (`{"accountType":"ApiKey",…}` with a `KIRO_API_KEY`, `BuilderId`,
 * `IamIdentityCenter`… for a stored login). Only its first line is the JSON:
 * an Identity Center login prints its profile after it. Anything it cannot
 * read for certain is undefined, so the caller asks the agent instead of
 * guessing. Account details are never passed on.
 */
export function parseKiroWhoami(output: string): ProviderReadiness | undefined {
  const text = output.trim();
  let parsed: unknown;
  try {
    parsed = JSON.parse(text.split('\n', 1)[0]!);
  } catch {
    if (/not logged in/i.test(text)) return readiness('unauthenticated', KIRO_SIGN_IN);
    if (/^authenticated with api key/im.test(text))
      return readiness('authenticated', SIGNED_IN_WITH_KEY);
    if (/^logged in with/im.test(text)) return readiness('authenticated', SIGNED_IN);
    return undefined;
  }
  if (typeof parsed !== 'object' || parsed === null) return undefined;
  const { accountType } = parsed as { accountType?: unknown };
  if (typeof accountType === 'string' && accountType)
    return readiness('authenticated', accountType === 'ApiKey' ? SIGNED_IN_WITH_KEY : SIGNED_IN);
  if ('account' in parsed)
    return parsed.account
      ? readiness('authenticated', SIGNED_IN)
      : readiness('unauthenticated', KIRO_SIGN_IN);
  return undefined;
}

/**
 * `whoami`'s answer for the environment it ran with: a login it names other
 * than the key, while a KIRO_API_KEY is set, is the stored login winning over
 * the key. Still signed in, as the agents are, but saying the key is unused.
 */
export function kiroWhoamiReadiness(
  output: { stdout: string; stderr: string },
  env: Record<string, string>
): ProviderReadiness | undefined {
  const whoami = parseKiroWhoami(output.stdout);
  if (whoami?.status !== 'authenticated' || !env.KIRO_API_KEY?.trim()) return whoami;
  const storedWins =
    whoami.message !== SIGNED_IN_WITH_KEY ||
    STORED_LOGIN_WINS.test(output.stderr) ||
    STORED_LOGIN_WINS.test(output.stdout);
  return storedWins ? { ...whoami, message: KIRO_KEY_UNUSED, warning: KIRO_KEY_UNUSED } : whoami;
}

async function whoami(input: SignInCheckInput): Promise<{ stdout: string; stderr: string }> {
  try {
    return await execProvider(input.binaryPath, ['whoami', '--format', 'json'], {
      cwd: input.cwd,
      env: input.env,
      timeout: 15000,
      maxBuffer: 1024 * 1024,
    });
  } catch (error) {
    return commandOutputs(error);
  }
}

/**
 * Reads `kiro-cli chat --list-models`, run with a KIRO_API_KEY: it asks Kiro
 * for the key's profile and models, which costs no credits. A key Kiro does
 * not take fails with "service error"; one that could not be sent (no
 * network) with "dispatch failure" (both seen on 3.10.0).
 */
export function kiroKeyTestReadiness(result: {
  ok: boolean;
  stdout: string;
  stderr: string;
}): ProviderReadiness {
  if (result.ok)
    return readiness(
      'authenticated',
      'Signs in with the Kiro API key it was given, which Kiro took.'
    );
  const said = lastLine(result.stderr) || lastLine(result.stdout) || 'it printed nothing';
  if (/service error/i.test(said))
    return readiness(
      'unauthenticated',
      `Kiro did not take the KIRO_API_KEY it was given (kiro-cli: ${said}). Give it a key from app.kiro.dev (paid Kiro plans only), or run ${KIRO_LOGIN} on this device to sign in.`
    );
  return readiness(
    'unknown',
    `Kiro could not be asked about the KIRO_API_KEY it was given (kiro-cli: ${said}).`
  );
}

/**
 * Tries a KIRO_API_KEY with Kiro, which `whoami` takes as given: only when
 * the key is what Kiro signs in with, never a stored login (null, and the
 * check's answer stands).
 */
export async function verifyKiroSignIn(input: SignInCheckInput): Promise<ProviderReadiness | null> {
  if (!input.env.KIRO_API_KEY?.trim()) return null;
  if (kiroWhoamiReadiness(await whoami(input), input.env)?.message !== SIGNED_IN_WITH_KEY)
    return null;
  try {
    const { stdout, stderr } = await execProvider(
      input.binaryPath,
      ['chat', '--list-models', '--format', 'json'],
      { cwd: input.cwd, env: input.env, timeout: 30000, maxBuffer: 1024 * 1024 }
    );
    return kiroKeyTestReadiness({ ok: true, stdout, stderr });
  } catch (error) {
    return kiroKeyTestReadiness({ ok: false, ...commandOutputs(error) });
  }
}

/** Reads the `initialize` answer: signed out, Kiro offers only its `kiro-login` method. */
export function kiroHandshakeReadiness(
  initialized: AcpInitializeResult,
  env: Record<string, string>
): ProviderReadiness {
  if (initialized.authMethods?.some((method) => method.id === KIRO_SIGNED_OUT_AUTH_METHOD))
    return readiness('unauthenticated', KIRO_SIGN_IN);
  return readiness('authenticated', env.KIRO_API_KEY?.trim() ? SIGNED_IN_WITH_KEY : SIGNED_IN);
}

const EDIT_TOOLS = new Set([
  'write',
  'append',
  'replace',
  'create',
  'edit_code',
  'editCode',
  'fs_write',
  'fsWrite',
  'fs_append',
  'str_replace',
]);
const EXECUTE_TOOLS = new Set(['run_command', 'runCommand', 'control_process', 'controlProcess']);

/** The ACP kind of the tool a Kiro permission request is for, from the tool it names. */
export function kiroPermissionKind(meta: KiroMeta): string | undefined {
  if (typeof meta.command === 'string' && meta.command) return 'execute';
  if (typeof meta.toolId !== 'string') return undefined;
  if (EXECUTE_TOOLS.has(meta.toolId)) return 'execute';
  if (EDIT_TOOLS.has(meta.toolId)) return 'edit';
  return undefined;
}

function mcpServerOf(toolCall: AcpToolCall): string | undefined {
  const meta = kiroMeta(toolCall._meta);
  const server = meta?.mcpTool?.identity?.serverName ?? meta?.serverName;
  return typeof server === 'string' && server ? server : undefined;
}

/**
 * A question Kiro asks through a permission request, which it does for a
 * client that has not declared Kiro's own question method: every option is an
 * `allow_once` carrying one answer, and the request names no tool.
 */
function isQuestion(request: AcpPermissionRequest & { _meta?: unknown }): boolean {
  return (
    request.options.length > 0 &&
    request.options.every((option) => option.kind === 'allow_once') &&
    kiroMeta(request._meta)?.toolId === undefined
  );
}

function question(context: AcpSessionContext, request: AcpPermissionRequest): Promise<unknown> {
  const { toolCall, options } = request;
  return context.askQuestions(
    [
      {
        id: toolCall.toolCallId,
        question: toolCall.title ?? 'Choose an option.',
        options: options.map((option) => ({ value: option.optionId, label: option.name })),
        multiSelect: false,
        allowCustomAnswer: false,
      },
    ],
    ([selected]) => ({ outcome: { outcome: 'selected', optionId: selected!.values[0] } })
  );
}

/** Kiro CLI's `kiro-cli acp`, on whichever agent engine Kiro picks for it. */
export const kiroAcp: AcpProviderHooks = {
  provider: 'kiro',
  label: 'Kiro CLI',
  defaultBinary: 'kiro-cli',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: true,
  },
  // No engine, agent, model or trust flags: the V3 engine refuses the V2
  // ones, and Kiro picks the engine itself (V3 for a client it recognises,
  // Switch Console among them, else its `acp.agentEngine` setting). What the
  // session can do is read from the handshake.
  launch: ({ binaryPath, env }) => ({ command: binaryPath, args: ['acp'], env }),
  loginCommand: KIRO_LOGIN,
  deviceLoginCommand: `${KIRO_LOGIN} --use-device-flow`,
  // Kiro reads this on Windows only. On macOS and Linux only its
  // `app.disableAutoupdates` setting turns its background updates off, which
  // Install from Switch sets (the plugin's `KIRO_INSTALL_COMMAND`); a session
  // never changes the person's settings.
  selfUpdateOffEnv: { KIRO_NO_AUTO_UPDATE: '1' },
  inheritEnv: ['KIRO_API_KEY'],
  // `whoami` reads the login without touching it, and takes a key as given
  // (Recheck tries one: `verifyKiroSignIn`). An answer it cannot read is
  // settled by the handshake, which a signed-out CLI answers with its
  // `kiro-login` method. Neither sends `authenticate`.
  checkSignIn: async ({ binaryPath, cwd, env, handshake }) => {
    const whoamiSaid = kiroWhoamiReadiness(await whoami({ binaryPath, cwd, env }), env);
    if (whoamiSaid?.status === 'authenticated') return whoamiSaid;
    if (whoamiSaid && !env.KIRO_API_KEY?.trim()) return whoamiSaid;
    return kiroHandshakeReadiness(await handshake(), env);
  },
  verifySignIn: verifyKiroSignIn,
  // Kiro's modes (vibe, spec, plan…) are workflows, not permission levels, so
  // the session keeps the agent the person configured and the runtime mode is
  // applied to its permission requests.
  mcpServerOf,
  itemType: (toolCall) =>
    kiroMeta(toolCall._meta)?.kind === 'agent-subtask' ? 'subagent' : undefined,
  permission: (context, request) => {
    if (isQuestion(request)) return question(context, request);
    // Kiro names the tool under the request's `_meta.kiro` and leaves the ACP
    // kind and MCP server off the tool call, where the adapter reads them to
    // type the approval, accept edits in auto-accept-edits and let the
    // session's own MCP servers through.
    const meta = kiroMeta((request as { _meta?: unknown })._meta);
    if (!meta) return undefined;
    const { toolCall } = request;
    toolCall.kind ??= kiroPermissionKind(meta);
    if (meta.mcpTool && !mcpServerOf(toolCall))
      toolCall._meta = {
        ...toolCall._meta,
        kiro: { ...kiroMeta(toolCall._meta), mcpTool: meta.mcpTool },
      };
    return undefined;
  },
};

export function createKiroAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(kiroAcp, options);
}
