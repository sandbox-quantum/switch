import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { win32 } from 'node:path';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks, AcpSessionContext } from '../acp/hooks';
import type { ItemType } from '../events';
import { execProvider } from '../provider-process';
import {
  commandOutput,
  loginWontHelp,
  readiness,
  signInWith,
  type ProviderReadiness,
} from '../readiness';

const CURSOR_LOGIN = 'agent login';
const SIGNED_OUT = /not logged in|login required|authentication required/i;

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

const ABOUT_TIMEOUT_MS = 15000;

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

/** Cursor's `agent acp`, with its questions, plans, todos and subagent tasks. */
export const cursorAcp: AcpProviderHooks = {
  provider: 'cursor',
  label: 'Cursor CLI',
  defaultBinary: 'agent',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: ({ binaryPath, env }) => ({ command: binaryPath, args: ['acp'], env }),
  loginCommand: CURSOR_LOGIN,
  // Grok Build's `grok` signs in by device code without a terminal; Cursor's
  // `agent login` already prints its page and waits.
  deviceLoginCommandFor: (binaryPath) =>
    /^grok(\.exe)?$/i.test(win32.basename(binaryPath)) ? 'grok login --device-code' : undefined,
  checkSignIn: async ({ binaryPath, cwd, env }) => {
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
          env,
          timeout: ABOUT_TIMEOUT_MS,
          maxBuffer: 1024 * 1024,
        })
      ).stdout;
    } catch (error) {
      output = commandOutput(error);
      failure = aboutFailure(error);
    }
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
  // the key and start a browser sign-in, which a host cannot finish.
  authMethodId: (env) => (env.CURSOR_API_KEY?.trim() ? undefined : 'cursor_login'),
  promptCapabilities: { image: true },
  // Cursor's own modes are workflows (agent, plan, ask), not permission
  // levels, so the runtime mode is enforced on its permission requests. Its
  // Auto-review classifier is not offered over ACP, so auto mode asks the way
  // approval-required does.
  sessionMode: () => 'agent',
  mcpServerOf: (toolCall) => {
    const server = toolCall.rawInput?.providerIdentifier;
    return typeof server === 'string' && server ? server : undefined;
  },
  itemType: (toolCall) =>
    toolCall.rawInput?._toolName === 'task' || toolCall.title?.startsWith('Task:')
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
