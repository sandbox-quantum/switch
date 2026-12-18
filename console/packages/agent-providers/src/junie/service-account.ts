import { z } from 'zod';

/**
 * A JetBrains service account given to Junie: an organisation's headless
 * sign-in for AI Seats (JetBrains Console), a client id and secret, and the
 * workspace when it is not the account's default. Junie reads them from
 * `JUNIE_SERVICE_ACCOUNT_ID`, `JUNIE_SERVICE_ACCOUNT_SECRET` and
 * `JUNIE_WORKSPACE_ID`, and keeps nothing of them on disk (Junie's
 * "Headless" and "Environment variables" docs, 2026-12). Switch gives it as
 * Junie's `api-key` login, whose credential is then this JSON rather than a
 * Junie API key; chat-ui's `junieServiceAccountCredential` makes the same, and
 * a test holds the two to one shape.
 */

export const JUNIE_SERVICE_ACCOUNT_VARIABLES = {
  id: 'JUNIE_SERVICE_ACCOUNT_ID',
  secret: 'JUNIE_SERVICE_ACCOUNT_SECRET',
  workspace: 'JUNIE_WORKSPACE_ID',
} as const;

const PRINTABLE = /^[\x21-\x7e]+$/;
const field = (max: number) => z.string().min(1).max(max).regex(PRINTABLE);

const serviceAccountSchema = z
  .object({
    v: z.literal(1),
    service_account: z
      .object({ id: field(512), secret: field(8192), workspace: field(512).optional() })
      .strict(),
  })
  .strict();

export type JunieServiceAccount = { id: string; secret: string; workspace?: string | undefined };

/** The `api-key` credential that gives Junie `account`. */
export function junieServiceAccountCredential(account: JunieServiceAccount): string {
  const parsed = serviceAccountSchema.parse({
    v: 1,
    service_account: {
      id: account.id,
      secret: account.secret,
      ...(account.workspace ? { workspace: account.workspace } : {}),
    },
  });
  return JSON.stringify(parsed);
}

/**
 * The service account a Junie `api-key` credential holds, or null where it
 * holds a Junie API key. A credential that starts as JSON but is not a
 * service account throws: it is no Junie API key either.
 */
export function parseJunieServiceAccount(credential: string): JunieServiceAccount | null {
  const text = credential.trim();
  if (!text.startsWith('{')) return null;
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    throw new Error('This Junie login is neither a Junie API key nor a JetBrains service account.');
  }
  const parsed = serviceAccountSchema.safeParse(value);
  if (!parsed.success)
    throw new Error('This Junie login is neither a Junie API key nor a JetBrains service account.');
  const { id, secret, workspace } = parsed.data.service_account;
  return { id, secret, ...(workspace ? { workspace } : {}) };
}

/**
 * Junie's environment for its `api-key` login: a service account's three
 * variables with `JUNIE_API_KEY` blank, or the Junie API key alone.
 */
export function junieApiKeyEnvironment(credential: string): Record<string, string> {
  const account = parseJunieServiceAccount(credential);
  if (!account) return { JUNIE_API_KEY: credential };
  return {
    JUNIE_API_KEY: '',
    [JUNIE_SERVICE_ACCOUNT_VARIABLES.id]: account.id,
    [JUNIE_SERVICE_ACCOUNT_VARIABLES.secret]: account.secret,
    [JUNIE_SERVICE_ACCOUNT_VARIABLES.workspace]: account.workspace ?? '',
  };
}

/** Whether `env` gives Junie a JetBrains service account: its id and secret both set. */
export function junieServiceAccountIn(env: Record<string, string | undefined>): boolean {
  return Boolean(
    env[JUNIE_SERVICE_ACCOUNT_VARIABLES.id]?.trim() &&
    env[JUNIE_SERVICE_ACCOUNT_VARIABLES.secret]?.trim()
  );
}
