import { z } from 'zod';

export const providerReadinessSchema = z.object({
  /**
   * `unconfirmed`: the CLI keeps a login where its check cannot read it (the
   * OS keychain), so it may well be signed in. Neither signed in nor out:
   * trying it with one real request (`verifySignIn`) is what can tell.
   */
  status: z.enum(['authenticated', 'unauthenticated', 'unconfigured', 'unconfirmed', 'unknown']),
  message: z.string(),
  models: z.array(z.object({ id: z.string(), name: z.string() })),
  /**
   * False when signing in with the provider's login command would not fix
   * what `message` says, so Console does not offer it. Absent from a check
   * older than this field, and wherever signing in may help.
   */
  loginHelps: z.boolean().optional(),
  /**
   * The command that signs in the executable checked, where it differs from
   * the provider's usual login command (an older runtime of the provider).
   */
  loginCommand: z.string().optional(),
  /**
   * Said of a login that works but is not the one the person may expect:
   * Kiro signs in with the login stored on the machine and ignores the
   * KIRO_API_KEY it was given. Shown beside "signed in", never instead of it.
   */
  warning: z.string().optional(),
  /**
   * When the login checked stops working by itself, where the check learned
   * it (an ISO time): GitHub names a fine-grained token's expiry in its
   * answers. Absent where nothing says.
   */
  expiresAt: z.string().optional(),
});
export type ProviderReadiness = z.infer<typeof providerReadinessSchema>;

/** Where a sign-in check runs: the provider's executable, in a directory, with an environment. */
export interface SignInCheckInput {
  binaryPath: string;
  cwd: string;
  env: Record<string, string>;
}

export function readiness(status: ProviderReadiness['status'], message: string): ProviderReadiness {
  return { status, message, models: [] };
}

/** `result`, marked as something the provider's login command cannot fix. */
export function loginWontHelp(result: ProviderReadiness): ProviderReadiness {
  return { ...result, loginHelps: false };
}

/**
 * What an agent's error says when it refused because it is not signed in.
 * Narrower than any mention of "auth": an MCP server's or a tool's
 * authorization failing is not the provider's sign-in.
 */
export const SIGNED_OUT_ERROR =
  /sign in|auth required|authentication required|unauthenticated|not logged in|not signed in/i;

/**
 * The command that signs in `provider`'s executable at `binaryPath`; null for
 * a provider Switch offers none for (Pi).
 */
export function loginCommandOf<Command extends string | null>(
  provider: { loginCommand: Command; loginCommandFor?(binaryPath: string): string },
  binaryPath: string
): string | Command {
  return provider.loginCommandFor?.(binaryPath) ?? provider.loginCommand;
}

/**
 * The sign-in command Console runs for the executable at `binaryPath`, with
 * no terminal: the provider's device flow where it has one, else its
 * sign-in command (`loginCommandOf`).
 */
export function consoleLoginCommandOf<Command extends string | null>(
  provider: {
    loginCommand: Command;
    loginCommandFor?(binaryPath: string): string;
    deviceLoginCommand?: string;
    deviceLoginCommandFor?(binaryPath: string): string | undefined;
  },
  binaryPath: string
): string | Command {
  return (
    provider.deviceLoginCommandFor?.(binaryPath) ??
    provider.deviceLoginCommand ??
    loginCommandOf(provider, binaryPath)
  );
}

export function signInWith(loginCommand: string): string {
  return `Run ${loginCommand} on this device to sign in.`;
}

/** Whether one real request (`verifySignIn`) could tell more than `status` does. */
export function worthTrying(status: ProviderReadiness['status']): boolean {
  return status === 'authenticated' || status === 'unconfirmed';
}

/** The last non-empty line of `text`, trimmed, or '' when it has none. */
export function lastLine(text: string): string {
  return (
    text
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
      .at(-1) ?? ''
  );
}

/**
 * The output of a status command a signed-out CLI may answer with a nonzero
 * exit: its stdout either way, or '' when it printed none.
 */
export function commandOutput(error: unknown): string {
  return typeof (error as { stdout?: unknown }).stdout === 'string'
    ? (error as { stdout: string }).stdout
    : '';
}

/** What a command that exited nonzero printed on stdout and stderr, each '' when nothing. */
export function commandOutputs(error: unknown): { stdout: string; stderr: string } {
  const stderr = (error as { stderr?: unknown }).stderr;
  return { stdout: commandOutput(error), stderr: typeof stderr === 'string' ? stderr : '' };
}
