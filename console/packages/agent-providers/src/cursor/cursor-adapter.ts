import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { win32 } from 'node:path';
import { grokBuildEnabled } from '@switch-console/shared';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks, AcpSessionContext } from '../acp/hooks';
import type { AcpToolCall } from '../acp/protocol';
import type { ItemType } from '../events';
import { execProvider } from '../provider-process';
import {
  commandOutput,
  loginWontHelp,
  readiness,
  signInWith,
  type ProviderReadiness,
} from '../readiness';
import type { JsonRpcError } from '../transport/stdio-json-rpc';

/**
 * Cursor became Grok Build on 2026-11-30. With the server's `grok_build` flag
 * on (`grokBuildEnabled`), the provider keeps the id `cursor`, so agents made
 * before keep running, and runs either CLI: Grok Build's `grok`, found first,
 * or Cursor's `agent` / `cursor-agent`. Off, it is Cursor's CLI as before.
 *
 * Either way `agent` may itself be Grok Build (its installer links `agent` to
 * `grok`, and so does Cursor's CLI switched with `cursor-agent update
 * --channel grok`), so what keeps such a machine working stays on with the
 * flag off: no `cursor_login` sent to Grok Build, which would wait on a
 * browser sign-in, its sign-in read from `models` where `about` answers with
 * its version, its `default` mode, its MCP tool calls, and a conversation it
 * hasn't got read as missing.
 */
const GROK_BUILD_LOGIN = 'grok login';
const CURSOR_LOGIN = 'agent login';
const SIGNED_OUT = /not logged in|login required|authentication required/i;
/** How long `about` (Cursor) or `models` (Grok Build) is given to answer. */
const ABOUT_TIMEOUT_MS = 15000;

/** Whether `binaryPath` is Grok Build's `grok` by its name. */
export function isGrokBuildBinary(binaryPath: string): boolean {
  return /^grok(\.exe)?$/i.test(win32.basename(binaryPath));
}

/**
 * `env` without an `XAI_API_KEY` set blank, which Grok Build would take as
 * its key (`grok models` answers "You are using XAI_API_KEY." to one).
 */
export function withoutBlankXaiKey(env: Record<string, string>): Record<string, string> {
  if (env.XAI_API_KEY === undefined || env.XAI_API_KEY.trim()) return env;
  const { XAI_API_KEY: _blank, ...rest } = env;
  return rest;
}

/**
 * Turns Grok Build's self-update off: run from `~/.grok/bin`, its stdio agent
 * otherwise replaces itself with the newest release in the background, moving
 * an agent off the version Switch installed and tested. Cursor's CLI ignores it.
 */
export const GROK_BUILD_SELF_UPDATE_OFF = { GROK_DISABLE_AUTOUPDATER: '1' } as const;

/** The environment either CLI runs with: no blank xAI key, and Grok Build's self-update off. */
export function cursorProviderEnv(env: Record<string, string>): Record<string, string> {
  return grokBuildEnabled() ? { ...withoutBlankXaiKey(env), ...GROK_BUILD_SELF_UPDATE_OFF } : env;
}

/**
 * The sign-in command for the CLI at `binaryPath`: what it is called, signing
 * in. Cursor's `agent login` while the provider is Cursor's CLI.
 */
export function grokBuildLoginCommand(binaryPath: string): string {
  return grokBuildEnabled() && (!binaryPath || isGrokBuildBinary(binaryPath))
    ? GROK_BUILD_LOGIN
    : CURSOR_LOGIN;
}

/**
 * What Grok Build answers `about` with under Cursor's name (`grok 1.0.106
 * (f5c6f2a85b5a)`), where Cursor's CLI names its account.
 */
const GROK_BUILD_VERSION = /^grok \d+\.\d+\.\d+/;

/** The `authenticate` methods Grok Build lists; Cursor's CLI lists only `cursor_login`. */
const GROK_BUILD_AUTH_METHODS = new Set(['grok.com', 'cached_token', 'xai.api_key', 'oidc']);

/**
 * Reads `grok models`, whose first line says how it signs in without asking
 * its servers: `You are not authenticated.`, `You are using XAI_API_KEY.`,
 * `You are logged in with …`, `You are authenticated via deployment key.`, or
 * that a model of its config carries its own key.
 */
export function parseGrokModels(
  output: string,
  loginCommand = GROK_BUILD_LOGIN
): ProviderReadiness {
  if (/You are not authenticated/i.test(output))
    return readiness('unauthenticated', signInWith(loginCommand));
  if (/You are using XAI_API_KEY/i.test(output))
    return readiness('authenticated', 'Signs in with the xAI API key in XAI_API_KEY.');
  const login = output.match(/You are logged in with ([^\n]*?)\.?[ \t]*$/im)?.[1]?.trim();
  if (login) return readiness('authenticated', `Signed in with ${login}.`);
  if (/You are authenticated via deployment key|is using its own API key/i.test(output))
    return readiness('authenticated', 'Signed in.');
  return readiness(
    'unknown',
    'Could not verify authentication. Check provider setup and try again.'
  );
}

/** Grok Build's sign-in: a key it was given, else what `models` says. */
async function checkGrokBuildSignIn({
  binaryPath,
  cwd,
  env,
}: {
  binaryPath: string;
  cwd: string;
  env: Record<string, string>;
}): Promise<ProviderReadiness> {
  // Like Cursor's key, an xAI key cannot be checked without a request.
  if (env.XAI_API_KEY?.trim())
    return readiness('authenticated', 'Signs in with the xAI API key it was given.');
  const loginCommand = grokBuildLoginCommand(binaryPath);
  let parsed: ProviderReadiness;
  try {
    const { stdout } = await execProvider(binaryPath, ['models'], {
      cwd,
      env: cursorProviderEnv(env),
      timeout: ABOUT_TIMEOUT_MS,
      maxBuffer: 1024 * 1024,
    });
    parsed = parseGrokModels(stdout, loginCommand);
  } catch (error) {
    parsed = parseGrokModels(commandOutput(error), loginCommand);
    if (parsed.status === 'unknown') return readiness('unknown', modelsFailure(error));
  }
  // Grok Build reads a Cursor API key only on some routes, and `models` never
  // counts it, so a machine given one can't be told signed in or out here.
  if (parsed.status === 'unauthenticated' && env.CURSOR_API_KEY?.trim())
    return readiness(
      'unknown',
      `Grok Build was given a Cursor API key, which this check can't confirm it signs in with. Give it an xAI API key, or run ${loginCommand} on this device.`
    );
  return parsed;
}

/** Why `grok models` gave no answer to read. */
function modelsFailure(error: unknown): string {
  const failed = error as { killed?: unknown; code?: unknown };
  if (failed.killed)
    return `Grok Build's models did not answer within ${ABOUT_TIMEOUT_MS / 1000} seconds, so its sign-in could not be checked.`;
  const exit = typeof failed.code === 'number' ? ` (exit ${failed.code})` : '';
  return `Grok Build's models failed${exit}, so its sign-in could not be checked.`;
}

/** Reads `agent about`, which names the signed-in account. */
export function parseCursorAbout(output: string): ProviderReadiness {
  if (
    /not logged in|not authenticated|login required|authentication required|not signed in/i.test(
      output
    )
  )
    return readiness('unauthenticated', signInWith(CURSOR_LOGIN));
  const email = output.match(/User Email(?:[ \t]*:[ \t]*|[ \t]+)(.+)/i)?.[1]?.trim();
  if (!email)
    return readiness(
      'unknown',
      'Could not verify authentication. Check provider setup and try again.'
    );
  return SIGNED_OUT.test(email)
    ? readiness('unauthenticated', signInWith(CURSOR_LOGIN))
    : readiness('authenticated', 'Signed in.');
}

/**
 * Why `agent about` gave no answer to read. It waits on Cursor's servers with
 * no time limit of its own, so one that can't get through is ended here.
 */
export function aboutFailure(error: unknown): string {
  const failed = error as { killed?: unknown; code?: unknown; stderr?: unknown; message?: unknown };
  if (failed.killed)
    return `Cursor's agent about did not answer within ${ABOUT_TIMEOUT_MS / 1000} seconds, so its sign-in could not be checked. Check that this machine reaches Cursor's servers, then check again.`;
  const said =
    (typeof failed.stderr === 'string' && failed.stderr.trim().split('\n').at(-1)?.trim()) ||
    (typeof failed.message === 'string' && failed.message.split('\n')[0]?.trim()) ||
    '';
  const exit = typeof failed.code === 'number' ? ` (exit ${failed.code})` : '';
  return `Cursor's agent about failed${exit}, so its sign-in could not be checked${said ? `: ${said.slice(0, 200)}` : '.'}`;
}

export const CURSOR_NEEDS_GIT_BASH =
  'Cursor runs commands through Git Bash, which isn’t installed on this computer. Install Git for Windows (https://git-scm.com/download/win), then check again.';

/**
 * Whether Git for Windows' Bash is on `path`: a `bash.exe` in a `bin` or
 * `usr\\bin` folder whose root holds `cmd\\git.exe`, whatever that root is
 * called (PortableGit, Scoop's `git\\current`). Switch Console and the agent
 * controller put Git's `bin` on PATH when Git is installed anywhere they know
 * or its `cmd` is on PATH (`withWindowsGitBashDir`, the same rule), so its
 * absence here means there is no Git Bash to run. The `bash.exe` in System32
 * is WSL's, not it.
 */
export function hasWindowsGitBash(
  path: string,
  fileExists: (file: string) => boolean = existsSync
): boolean {
  return path
    .split(';')
    .map((entry) => entry.replace(/[\\/]+$/, ''))
    .some((dir) => {
      const root = dir.match(/^(.+?)\\(?:usr\\)?bin$/i)?.[1];
      return (
        root !== undefined &&
        fileExists(win32.join(dir, 'bash.exe')) &&
        fileExists(win32.join(root, 'cmd', 'git.exe'))
      );
    });
}

interface CursorQuestion {
  title?: string;
  questions: Array<{
    id: string;
    prompt: string;
    options: Array<{ id: string; label: string }>;
    allowMultiple?: boolean;
  }>;
}
interface CursorPlan {
  name?: string;
  plan: string;
}

function question(context: AcpSessionContext, params: CursorQuestion): Promise<unknown> {
  return context.askQuestions(
    params.questions.map((q) => ({
      id: q.id,
      header: params.title,
      question: q.prompt,
      options: q.options.map((o) => ({ label: o.label, value: o.id })),
      multiSelect: q.allowMultiple ?? false,
      allowCustomAnswer: false,
    })),
    (selected) => ({
      outcome: {
        outcome: 'answered',
        answers: selected.map(({ questionId, values }) => ({
          questionId,
          selectedOptionIds: values,
        })),
      },
    })
  );
}

function plan(context: AcpSessionContext, params: CursorPlan): Promise<unknown> {
  return context.requestDecision({
    requestType: 'tool_approval',
    title: params.name ?? 'Approve plan',
    detail: params.plan,
    options: [
      { decision: 'accept', label: 'Approve plan', response: { outcome: { outcome: 'accepted' } } },
      { decision: 'decline', label: 'Reject plan', response: { outcome: { outcome: 'rejected' } } },
      { decision: 'cancel', label: 'Cancel', response: { outcome: { outcome: 'cancelled' } } },
    ],
  });
}

function extensionItem(
  context: AcpSessionContext,
  title: string,
  params: unknown,
  type: ItemType
): void {
  const data = params as { toolCallId?: string; agentId?: string; description?: string };
  context.completeItem({
    id: data.toolCallId ?? randomUUID(),
    type,
    status: 'completed',
    title: data.description ?? title,
    text: JSON.stringify(params, null, 2),
    ...(data.agentId ? { nativeChildId: data.agentId } : {}),
  });
}

/** What Grok Build says of one of its tools, in a tool call's `_meta`. */
function grokBuildTool(toolCall: AcpToolCall): { name?: unknown; kind?: unknown } | undefined {
  const tool = toolCall._meta?.['x.ai/tool'];
  return tool && typeof tool === 'object'
    ? (tool as { name?: unknown; kind?: unknown })
    : undefined;
}

/**
 * The session MCP server a tool call is on. Cursor's CLI names it in
 * `rawInput.providerIdentifier`, but 2026.12 asks permission before it says so,
 * titling the request `<server>-<tool>: <tool>` (`switch-post_message:
 * post_message`). Grok Build calls every MCP tool through its `use_tool`, whose
 * `tool_name` is `<server>__<tool>`. The last two are taken only for a server
 * the session registered.
 */
export function cursorMcpServerOf(
  toolCall: AcpToolCall,
  servers: ReadonlySet<string>
): string | undefined {
  const input = toolCall.rawInput;
  const named = input?.providerIdentifier;
  if (typeof named === 'string' && named) return named;
  if (grokBuildTool(toolCall)?.name === 'use_tool' || input?.variant === 'UseTool') {
    const tool = input?.tool_name;
    return typeof tool === 'string'
      ? [...servers].find((name) => tool.startsWith(`${name}__`))
      : undefined;
  }
  if (toolCall.kind !== undefined && toolCall.kind !== 'other') return undefined;
  const [qualified, tool, ...rest] = (toolCall.title ?? '').split(': ');
  if (!qualified || !tool || rest.length > 0) return undefined;
  return [...servers].find((name) => qualified === `${name}-${tool}`);
}

/**
 * Whether the answer to resuming a conversation says there is no such
 * conversation: Cursor's CLI answers `Invalid params` with `Session "<id>" not
 * found`, and Grok Build `Path not found.` (`FS_NOT_FOUND`), which is also what
 * a conversation Cursor's CLI kept gets once Grok Build has replaced it.
 */
export function cursorConversationMissing(error: JsonRpcError): boolean {
  const data = error.data as { code?: unknown; message?: unknown } | undefined;
  if (error.code === -32603 && data?.code === 'FS_NOT_FOUND') return true;
  return (
    error.code === -32602 &&
    typeof data?.message === 'string' &&
    /^Session ".*" not found$/.test(data.message)
  );
}

/**
 * Cursor's `agent acp`, or with `grok_build` on Grok Build's `grok agent
 * stdio` too (Grok Build answers `agent acp` as well), with Cursor's
 * questions, plans, todos and subagent tasks.
 */
export const cursorAcp: AcpProviderHooks = {
  failedReply: cursorFailedReply,
  provider: 'cursor',
  get label() {
    return grokBuildEnabled() ? 'Grok Build' : 'Cursor CLI';
  },
  // A session given no executable: `agent` is Cursor's CLI or Grok Build
  // (whose installer links it), so an agent made before the rename still runs.
  defaultBinary: 'agent',
  // Where Grok Build keeps its login and config, when not in `~/.grok`: passed
  // with `grok_build` off too, for a machine whose `agent` is Grok Build.
  // Cursor's CLI reads no such variable.
  inheritEnv: ['GROK_HOME'],
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env }) => ({
    command: binaryPath,
    args: grokBuildEnabled() && isGrokBuildBinary(binaryPath) ? ['agent', 'stdio'] : ['acp'],
    env: cursorProviderEnv(env),
  }),
  get loginCommand() {
    return grokBuildEnabled() ? GROK_BUILD_LOGIN : CURSOR_LOGIN;
  },
  loginCommandFor: grokBuildLoginCommand,
  // Grok Build's `grok` signs in by device code without a terminal; Cursor's
  // `agent login` already prints its page and waits.
  deviceLoginCommandFor: (binaryPath) =>
    /^grok(\.exe)?$/i.test(win32.basename(binaryPath)) ? 'grok login --device-code' : undefined,
  checkSignIn: async ({ binaryPath, cwd, env }) => {
    if (grokBuildEnabled() && isGrokBuildBinary(binaryPath))
      return checkGrokBuildSignIn({ binaryPath, cwd, env });
    // `about` and `status` answer "Not logged in" whatever API key they run
    // with, so a key cannot be checked without spending a request: it is taken
    // as given, and a bad one fails the first turn.
    if (env.CURSOR_API_KEY?.trim())
      return readiness('authenticated', 'Signs in with the Cursor API key it was given.');
    let output: string;
    let failure: string | null = null;
    try {
      output = (
        await execProvider(binaryPath, ['about'], {
          cwd,
          env: cursorProviderEnv(env),
          timeout: ABOUT_TIMEOUT_MS,
          maxBuffer: 1024 * 1024,
        })
      ).stdout;
    } catch (error) {
      output = commandOutput(error);
      failure = aboutFailure(error);
    }
    // Grok Build under Cursor's name answers with its version alone, with the
    // flag off too: that machine's `agent` is Grok Build either way.
    if (GROK_BUILD_VERSION.test(output.trim()))
      return checkGrokBuildSignIn({ binaryPath, cwd, env });
    const parsed = parseCursorAbout(output);
    const result = parsed.status === 'unknown' && failure ? readiness('unknown', failure) : parsed;
    // Its installer says so and finishes anyway: signed in, Cursor would still
    // fail every command it runs.
    if (
      process.platform === 'win32' &&
      result.status === 'authenticated' &&
      !hasWindowsGitBash(env.Path ?? env.PATH ?? '')
    )
      return loginWontHelp(readiness('unconfigured', CURSOR_NEEDS_GIT_BASH));
    return result;
  },
  // With an API key the CLI is signed in already; `cursor_login` would ignore
  // the key and start a browser sign-in, which a host cannot finish. Grok
  // Build picks its own method at `initialize` (its stored login, or a working
  // XAI_API_KEY) and answers `session/new` with "Authentication required" when
  // it has none, so it is sent none: its browser sign-in waits for a page
  // nobody may be at.
  authMethodId: (env, _binaryPath, offered = []) =>
    env.CURSOR_API_KEY?.trim() ||
    (!offered.includes('cursor_login') && offered.some((id) => GROK_BUILD_AUTH_METHODS.has(id)))
      ? undefined
      : 'cursor_login',
  conversationMissing: cursorConversationMissing,
  promptCapabilities: { image: true },
  // Cursor's own modes are workflows (agent, plan, ask), not permission
  // levels, so the runtime mode is enforced on its permission requests. Its
  // Auto-review classifier is not offered over ACP, so auto mode asks the way
  // approval-required does. Grok Build calls its agent workflow `default`.
  sessionMode: (_mode, modes) =>
    modes?.availableModes.some((mode) => mode.id === 'default') &&
    !modes.availableModes.some((mode) => mode.id === 'agent')
      ? 'default'
      : 'agent',
  mcpServerOf: cursorMcpServerOf,
  // Cursor's `task` tool, and with `grok_build` on Grok Build's
  // `spawn_subagent` (its kind `task`).
  itemType: (toolCall) =>
    toolCall.rawInput?._toolName === 'task' ||
    toolCall.title?.startsWith('Task:') ||
    (grokBuildEnabled() && grokBuildTool(toolCall)?.kind === 'task')
      ? 'subagent'
      : undefined,
  extensions: (context, on) => {
    for (const prefix of ['cursor/', '_cursor/']) {
      on.request(`${prefix}ask_question`, (params) => question(context, params as CursorQuestion));
      on.request(`${prefix}create_plan`, (params) => plan(context, params as CursorPlan));
      for (const [method, title, type] of [
        ['update_todos', 'Tasks', 'tool_call'],
        ['task', 'Subagent task', 'subagent'],
        ['generate_image', 'Generated image', 'tool_call'],
      ] as const) {
        on.notification(`${prefix}${method}`, (params) =>
          extensionItem(context, title, params, type)
        );
        on.request(`${prefix}${method}`, (params) => {
          extensionItem(context, title, params, type);
          return {};
        });
      }
    }
  },
};

export function createCursorAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(cursorAcp, options);
}

/**
 * What Cursor's CLI writes into its reply in place of failing the prompt: a
 * set phrase for an error the person must act on, or `Error: <class>:
 * <message>` for any other, as the reply's last paragraph.
 */
const CURSOR_ACTION_REPLIES = new Set([
  'Upgrade your plan to continue',
  'Add a payment method to continue',
  'Please sign in to continue',
  'Check your settings to continue',
]);

export function cursorFailedReply(reply: string): string | undefined {
  const last =
    reply
      .trim()
      .split(/\n\s*\n/)
      .pop()
      ?.trim() ?? '';
  if (CURSOR_ACTION_REPLIES.has(last)) return last;
  const error = /^Error: [A-Z]\w*Error: ([\s\S]+)$/.exec(last);
  return error ? error[1]!.trim() : undefined;
}
