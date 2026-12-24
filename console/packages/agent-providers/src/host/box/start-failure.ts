import { readFile, stat } from 'node:fs/promises';
import { join } from 'node:path';
import { z } from 'zod';
import { AI_PROVIDERS_PAGE, providerName } from '../../sign-in-guidance';

/**
 * Why a session could not start, as far as its room needs to know:
 * `no_login` when the provider is not signed in, `setup` for any other
 * failure the session host recorded, and `unknown` for one it did not (it
 * exited without saying, or started but would not take the message).
 */
export type StartFailureKind = 'no_login' | 'setup' | 'unknown';

/** Thrown by a session host whose provider is not signed in. */
export class NotSignedInError extends Error {
  readonly kind = 'no_login' as const;
  constructor(message: string) {
    super(message);
    this.name = 'NotSignedInError';
  }
}

/**
 * Throws `NotSignedInError` when an OpenCode session on a box would start
 * with no login from Switch: neither one the provider gateway fronts
 * (\`OPENCODE_AUTH_CONTENT\`) nor one written to the agent's OpenCode data
 * folder (\`XDG_DATA_HOME\`). OpenCode itself starts without one, and its
 * first turn then fails on a model it can't find, saying nothing of a login.
 */
export async function requireOpenCodeLogin(env: Record<string, string | undefined>): Promise<void> {
  if (env.OPENCODE_AUTH_CONTENT) return;
  const data = env.XDG_DATA_HOME;
  if (data) {
    try {
      if ((await stat(join(data, 'opencode', 'auth.json'))).isFile()) return;
    } catch {
      // No login written there.
    }
  }
  throw new NotSignedInError(
    'OpenCode is not signed in: Switch holds no OpenCode login for this agent.'
  );
}

/** The kind a session host records beside its failure message in `failure.json`. */
export function recordedKindOf(error: unknown): Exclude<StartFailureKind, 'unknown'> {
  return error instanceof NotSignedInError ? 'no_login' : 'setup';
}

/** The kind the session host at `sessionRoot` recorded with its last failure. */
export async function readStartFailureKind(sessionRoot: string): Promise<StartFailureKind> {
  try {
    const recorded = z
      .object({ message: z.string(), kind: z.enum(['no_login', 'setup']).optional() })
      .safeParse(
        JSON.parse(await readFile(join(sessionRoot, 'supervisor', 'failure.json'), 'utf8'))
      );
    return recorded.success ? (recorded.data.kind ?? 'unknown') : 'unknown';
  } catch {
    return 'unknown';
  }
}

/**
 * The agent's page, as a Markdown link: it opens the page in Switch Console,
 * and Switch rewrites it for a chat app to the web dashboard's, which shows
 * why the agent can't start.
 */
export function agentPageLink(agentId: string): string {
  return `[this agent's page](switchdash://open/agent/${encodeURIComponent(agentId)}?tab=settings)`;
}

/**
 * The one "kept" line a message gets when its session can't start, in the
 * agreed wording. Never the raw failure: that names commands a hosted user
 * can't run, and goes to the log and to the agent's page (`agentPageLink`),
 * which only its owner reads.
 */
export function keptLine(
  kind: StartFailureKind,
  owner: string | null,
  provider: string,
  agentId: string
): string {
  const who = owner ? `My owner (@${owner})` : 'My owner';
  switch (kind) {
    case 'no_login':
      return `I can't start yet: ${providerName(provider)} isn't signed in on Switch Cloud. ${who} can sign it in from ${AI_PROVIDERS_PAGE}. I've kept your message, so there's no need to send it again. I'll answer as soon as I can.`;
    case 'setup':
      // The no-login line with its middle sentence changed; "there's no AI
      // login" would be untrue here, so the opening stops at "yet".
      return `I can't start yet. ${who} can see why on ${agentPageLink(agentId)}. I've kept your message, so there's no need to send it again. I'll answer as soon as I can.`;
    case 'unknown':
      return "I can't start a session right now. I've kept your message and I'll answer as soon as I can.";
  }
}

/** Posted once a kept message waited its limit without a start; it is never answered later. */
export const START_LET_GO_MESSAGE =
  "I still couldn't start, so I've let your message go. Send it again once I'm back.";

/** Posted for each message a session still owed when it is closed (deleted) in Console. */
export const SESSION_CLOSED_MESSAGE =
  "My session was closed, so I've let your message go. Send it again if you still need it.";
