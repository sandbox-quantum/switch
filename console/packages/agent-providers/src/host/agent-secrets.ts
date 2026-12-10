import { readFile, rename, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { agentFetch, RelayNotProvenError } from '@sandboxaq/switch-agent-runtime';
import { z } from 'zod';
import { type SealedLogin, sealedLoginSchema } from '../sealed-login';
import {
  recordSecretCheck,
  type SecretInstant,
  type SecretLease,
  secretLeaseEnded,
  type SecretScope,
} from '../sealed-secret';
import type { Redactions } from './redaction';
import type { ServiceEndpoint } from './service-access';
import type { ServiceNotices } from './service-notices';
import type { HostAsk } from './session-channel';
import {
  createSessionSecretsDir,
  removeSessionSecretsAt,
  writeSessionSecretFile,
} from './session-secret-files';

/**
 * A person's own secrets, delivered into an agent's session as it starts
 * (`docs/design/agent-secrets-v1.md`).
 *
 * The watcher reads the agent's secret grants from Switch, opens each with
 * the machine's key through `SecretOpener`, records the delivery with Switch
 * and only then hands the values to the session host over its pipe. Switch
 * unreachable, or the delivery not recorded, starts the session without its
 * secrets, and the session says so. A machine with no opener (its sessions
 * run outside the agent controller's process) cannot open a secret yet, and
 * a session of an agent given some says that instead.
 */

/**
 * Opens one sealed secret with this machine's key, for the controller and
 * agent the controller itself runs, never for ones Switch names. Throws,
 * saying why without the value, when it does not open. `controllerId` is
 * that controller's own id, which its secret files are kept under.
 */
export type SecretOpener = ((grant: { scope: SecretScope; sealed: SealedLogin }) => string) & {
  readonly controllerId: string;
};

const grantsResponseSchema = z.object({
  grants: z.array(
    z.object({
      grant_id: z.string().min(1),
      revision: z.number().int(),
      scope: z.unknown(),
      sealed: z.unknown(),
    })
  ),
});

const scopeBase = {
  controllerId: z.string(),
  agentId: z.string(),
  secretId: z.string(),
  name: z.string(),
  expiresAt: z.string().nullable(),
  sessionMaxSeconds: z.number(),
};
export const secretScopeSchema: z.ZodType<SecretScope> = z.union([
  z.strictObject({ ...scopeBase, delivery: z.enum(['env', 'file']) }),
  z.strictObject({
    ...scopeBase,
    delivery: z.literal('hidden'),
    url: z.string(),
    headerName: z.string(),
    headerTemplate: z.string(),
  }),
]);

/** A secret as the session host is handed it. */
const deliveredSecretSchema = z.object({
  grantId: z.string().min(1),
  scope: secretScopeSchema,
  value: z.string().min(1),
});
export type DeliveredSecret = z.infer<typeof deliveredSecretSchema>;
export type HiddenSecret = DeliveredSecret & {
  scope: Extract<SecretScope, { delivery: 'hidden' }>;
};

/** The watcher's answer to a session host's `agent-secrets` ask. */
export const agentSecretsAnswerSchema = z.object({
  secrets: z.array(deliveredSecretSchema),
  notices: z.array(z.string()),
});
export type AgentSecretsAnswer = z.infer<typeof agentSecretsAnswerSchema>;

type RawGrant = z.infer<typeof grantsResponseSchema>['grants'][number];

function agentUrl(switchEndpoint: ServiceEndpoint, route: string): string {
  return (
    switchEndpoint.endpoint.replace(/\/$/, '') +
    `/agents/${encodeURIComponent(switchEndpoint.agentId)}/${route}`
  );
}

async function callSwitch(
  switchEndpoint: ServiceEndpoint,
  route: string,
  init: Parameters<typeof agentFetch>[2],
  what: string,
  fetchImpl: typeof fetch
): Promise<Response> {
  let response: Response;
  try {
    response = await agentFetch(
      switchEndpoint,
      agentUrl(switchEndpoint, route),
      { ...init, redirect: 'error', signal: AbortSignal.timeout(15_000) },
      fetchImpl
    );
  } catch (error) {
    if (error instanceof RelayNotProvenError)
      throw new Error(`${what} was not read: ${error.message}`);
    throw new Error(
      `Switch could not be reached for ${what}: ${error instanceof Error ? error.message : String(error)}`
    );
  }
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error(`Switch refused ${what} (HTTP ${response.status}).`);
  }
  return response;
}

/** The agent's secret grants on the machine that runs it now, each sealed to its key. */
export async function readSecretGrants(
  switchEndpoint: ServiceEndpoint,
  fetchImpl: typeof fetch = fetch
): Promise<RawGrant[]> {
  const response = await callSwitch(
    switchEndpoint,
    'secret-grants',
    {},
    "this agent's secret grants",
    fetchImpl
  );
  return grantsResponseSchema.parse(await response.json()).grants;
}

/** Records with Switch that these grants, at these revisions, were delivered into `sessionId`. */
export async function recordSecretDeliveries(
  switchEndpoint: ServiceEndpoint,
  sessionId: string,
  deliveries: { grant_id: string; revision: number }[],
  fetchImpl: typeof fetch = fetch
): Promise<void> {
  const response = await callSwitch(
    switchEndpoint,
    'secret-deliveries',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, deliveries }),
    },
    "the delivery of this agent's secrets",
    fetchImpl
  );
  await response.body?.cancel();
}

export function secretsNotDeliveredNotice(reason: string): string {
  return `This session started without its agent's secrets: ${reason.replace(/\.$/, '')}. They are delivered again when the session next starts.`;
}

function namesOf(grants: RawGrant[]): string {
  const names = grants.map((grant) => {
    const scope = secretScopeSchema.safeParse(grant.scope);
    return scope.success ? scope.data.name : grant.grant_id;
  });
  return names.join(', ');
}

/**
 * `items` without any whose names differ only in case: one MCP server name,
 * and on Windows one variable, would take both, so neither is used and a
 * notice names them. An item with no name (null) is kept.
 */
function withoutCaseCollisions<T>(
  items: T[],
  nameOf: (item: T) => string | null
): { kept: T[]; notices: string[] } {
  const named = new Map<string, string[]>();
  for (const item of items) {
    const name = nameOf(item);
    if (name !== null)
      named.set(name.toLowerCase(), [...(named.get(name.toLowerCase()) ?? []), name]);
  }
  const collided = [...named.values()].filter((names) => names.length > 1);
  return {
    kept: items.filter((item) => {
      const name = nameOf(item);
      return name === null || named.get(name.toLowerCase())!.length === 1;
    }),
    notices: collided.map(
      (names) =>
        `The secrets ${names.join(' and ')} were not delivered to this session: their names differ only in case. Rename one of them in Switch Console.`
    ),
  };
}

/** Why a leased secret may no longer be used at `at`, or null while it may. */
function leaseEndedWhy(lease: SecretLease, scope: SecretScope, at: SecretInstant): string | null {
  switch (secretLeaseEnded(lease, scope, at)) {
    case null:
      return null;
    case 'offline':
      return 'Switch could not be reached to confirm it for an hour';
    case 'expired':
      return `it expired at ${scope.expiresAt}`;
    case 'session-limit':
      return 'its time in this session is up';
  }
}

/** A secret delivered into a running session, at the revision read for it. */
export type LeasedSecret = {
  grantId: string;
  revision: number;
  scope: SecretScope;
  lease: SecretLease;
};

/**
 * The secrets each running session of an agent was delivered, held by its
 * watcher from the moment it answers a session's host until that host is
 * gone, and checked against Switch's grants every `GRANTS_CHECK_MS`.
 */
export class SecretLeases {
  private readonly sessions = new Map<string, LeasedSecret[]>();
  /** Sessions found holding a secret they may no longer use, until their host is gone. */
  private readonly ending = new Set<string>();

  get size(): number {
    return this.sessions.size + this.ending.size;
  }

  /** What `sessionId`'s host was delivered as it started, replacing what an earlier host of it held. */
  hold(sessionId: string, secrets: LeasedSecret[]): void {
    this.ending.delete(sessionId);
    if (secrets.length === 0) this.sessions.delete(sessionId);
    else this.sessions.set(sessionId, secrets);
  }

  /**
   * Checks every held secret against the agent's grants as `read` returns
   * them: a grant gone or at another revision was revoked or changed, and one
   * still there is confirmed. A read that fails confirms nothing, so a
   * session Switch cannot confirm for an hour is ended too, as is one past
   * its secret's session limit or expiry. Sessions whose host is no longer
   * `live` are forgotten first, and nothing is read when none holds a secret.
   *
   * Returns, per session to end, what to tell it. One found earlier whose
   * host is still live is returned again, with nothing more to tell it, so
   * a stop that failed is tried again; it is forgotten once its host is gone
   * or a new host of it is delivered to. A session delivered again while the
   * grants were being read is judged on the next check, against grants read
   * after its delivery.
   */
  async recheck(input: {
    live: (sessionId: string) => boolean;
    read: () => Promise<RawGrant[]>;
    now: () => SecretInstant;
  }): Promise<Map<string, string[]>> {
    for (const sessionId of [...this.sessions.keys()])
      if (!input.live(sessionId)) this.sessions.delete(sessionId);
    for (const sessionId of [...this.ending])
      if (!input.live(sessionId)) this.ending.delete(sessionId);
    const ended = new Map<string, string[]>([...this.ending].map((sessionId) => [sessionId, []]));
    if (this.sessions.size === 0) return ended;
    const before = new Map(this.sessions);
    let revisions: Map<string, number> | null = null;
    try {
      revisions = new Map((await input.read()).map((grant) => [grant.grant_id, grant.revision]));
    } catch (error) {
      console.warn(
        `Could not recheck this agent's secret grants with Switch: ${error instanceof Error ? error.message : String(error)}. A session keeps its secrets for an hour after Switch last confirmed them.`
      );
    }
    const at = input.now();
    for (const [sessionId, held] of before) {
      if (this.sessions.get(sessionId) !== held) continue;
      const notices: string[] = [];
      const kept = held.map((secret) => {
        const revision = revisions?.get(secret.grantId);
        let why: string | null;
        if (revisions !== null && revision === undefined) why = 'its owner revoked it';
        else if (revisions !== null && revision !== secret.revision) why = 'its owner changed it';
        else {
          const lease = recordSecretCheck(secret.lease, { confirmed: revisions !== null, at });
          why = leaseEndedWhy(lease, secret.scope, at);
          secret = { ...secret, lease };
        }
        if (why !== null) notices.push(secretEndedNotice(secret.scope.name, why));
        return secret;
      });
      if (notices.length === 0) {
        this.sessions.set(sessionId, kept);
        continue;
      }
      this.sessions.delete(sessionId);
      this.ending.add(sessionId);
      ended.set(sessionId, notices);
    }
    return ended;
  }
}

function secretEndedNotice(name: string, why: string): string {
  return `This session was stopped because it holds the secret ${name} and ${why}. Its next start gets the agent's secrets as they are then.`;
}

/** What is persisted of when each grant was first delivered into the session at `sessionRoot`. */
async function readDeliveredAt(sessionRoot: string): Promise<Record<string, string>> {
  try {
    return deliveredRecordSchema.parse(
      JSON.parse(await readFile(join(sessionRoot, DELIVERED_FILE), 'utf8'))
    ).deliveredAt;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return {};
    throw error;
  }
}

/**
 * The secrets for one session start. Every value is added to `redactions`
 * as it is opened, before the delivery is recorded or anything is answered.
 * A secret whose time in this session is up, counted from its first delivery
 * into it (`keepDeliveredAt`), is not delivered again. What is delivered is
 * held in `leases` before the answer is returned, so no delivered secret goes
 * unchecked.
 */
export async function deliverAgentSecrets(input: {
  endpoint: ServiceEndpoint;
  sessionId: string;
  sessionRoot: string;
  /** Null where this process holds no sealing key. */
  openSecret: SecretOpener | null;
  redactions: Redactions;
  leases: SecretLeases;
  now: () => SecretInstant;
  fetch: typeof fetch;
}): Promise<AgentSecretsAnswer> {
  // A new host of the session holds nothing its last host was delivered until this delivery says so.
  input.leases.hold(input.sessionId, []);
  // Before the read, so a lease is never thought confirmed later than Switch confirmed it.
  const readAt = input.now();
  let grants: RawGrant[];
  try {
    grants = await readSecretGrants(input.endpoint, input.fetch);
  } catch (error) {
    return {
      secrets: [],
      notices: [secretsNotDeliveredNotice(error instanceof Error ? error.message : String(error))],
    };
  }
  if (grants.length === 0) return { secrets: [], notices: [] };
  if (input.openSecret === null)
    return {
      secrets: [],
      notices: [
        `This session started without its agent's secrets (${namesOf(grants)}): this machine runs it where secrets cannot be opened yet.`,
      ],
    };
  const deliveredAt = await readDeliveredAt(input.sessionRoot);
  const distinct = withoutCaseCollisions(grants, (grant) => {
    const scope = secretScopeSchema.safeParse(grant.scope);
    return scope.success ? scope.data.name : null;
  });
  const notices: string[] = [...distinct.notices];
  const opened: (DeliveredSecret & { revision: number; lease: SecretLease })[] = [];
  for (const grant of distinct.kept) {
    let name = grant.grant_id;
    try {
      const scope = secretScopeSchema.parse(grant.scope);
      name = scope.name;
      const first = deliveredAt[grant.grant_id];
      const lease = {
        deliveredAt: first === undefined ? readAt.wall : new Date(first),
        heldSince: readAt,
        lastConfirmedMono: readAt.mono,
      };
      const ended = leaseEndedWhy(lease, scope, readAt);
      if (ended !== null) throw new Error(ended);
      const sealed = sealedLoginSchema.parse(grant.sealed);
      const value = input.openSecret({ scope, sealed });
      input.redactions.add(value);
      opened.push({ grantId: grant.grant_id, revision: grant.revision, scope, value, lease });
    } catch (error) {
      const reason =
        error instanceof z.ZodError
          ? 'Switch sent it malformed'
          : error instanceof Error
            ? error.message
            : String(error);
      notices.push(
        `The secret ${name} was not delivered to this session: ${reason.replace(/\.$/, '')}.`
      );
    }
  }
  if (opened.length === 0) return { secrets: [], notices };
  try {
    await recordSecretDeliveries(
      input.endpoint,
      input.sessionId,
      opened.map((secret) => ({ grant_id: secret.grantId, revision: secret.revision })),
      input.fetch
    );
  } catch (error) {
    return {
      secrets: [],
      notices: [
        ...notices,
        secretsNotDeliveredNotice(error instanceof Error ? error.message : String(error)),
      ],
    };
  }
  await keepDeliveredAt(
    input.sessionRoot,
    opened.map((secret) => secret.grantId),
    readAt.wall
  );
  input.leases.hold(
    input.sessionId,
    opened.map(({ grantId, revision, scope, lease }) => ({ grantId, revision, scope, lease }))
  );
  return {
    secrets: opened.map(({ grantId, scope, value }) => ({ grantId, scope, value })),
    notices,
  };
}

const DELIVERED_FILE = 'secrets.json';
const deliveredRecordSchema = z.strictObject({ deliveredAt: z.record(z.string(), z.string()) });

/**
 * When each grant was first delivered into the session at `sessionRoot`, ISO-8601:
 * an earlier time already recorded is kept, so a host restarted, or started
 * once without its secrets, does not move a secret's session limit.
 * Timestamps only, never a value.
 */
export async function keepDeliveredAt(
  sessionRoot: string,
  grantIds: string[],
  now: Date
): Promise<Record<string, string>> {
  const path = join(sessionRoot, DELIVERED_FILE);
  const deliveredAt = await readDeliveredAt(sessionRoot);
  for (const grantId of grantIds) deliveredAt[grantId] ??= now.toISOString();
  const temporary = `${path}.next`;
  await writeFile(temporary, JSON.stringify({ deliveredAt }), { mode: 0o600 });
  await rename(temporary, path);
  return deliveredAt;
}

/** A session's secrets as its host starts it. */
export type SessionSecrets = {
  env: Record<string, string>;
  hidden: HiddenSecret[];
  /** The session's private folder of file secrets; null when it has none. */
  filesDir: string | null;
  /** What the agent is told with its context: where its file secrets are, and any notice. */
  context: string[];
};

/**
 * The session host's half: asks its parent for the session's secrets, adds
 * each value to `redactions` before anything else uses it, writes the file
 * ones into the session's private folder and records when each was first
 * delivered. A parent that cannot answer (no room watcher runs for the
 * agent, say) starts the session without them, and it says so unless
 * `readGrants` shows the agent has none. Removing the folder is the
 * caller's, when the session ends.
 */
export async function receiveSessionSecrets(input: {
  root: string;
  sessionId: string;
  ask: (ask: HostAsk) => Promise<unknown>;
  /** The agent's secret grants as Switch lists them, sealed; never opened here. */
  readGrants: () => Promise<unknown[]>;
  redactions: Redactions;
  notices: ServiceNotices;
  now: Date;
}): Promise<SessionSecrets> {
  let answer: AgentSecretsAnswer;
  try {
    answer = agentSecretsAnswerSchema.parse(await input.ask({ type: 'agent-secrets' }));
  } catch (error) {
    // Asked of Switch only on this path: an agent given no secrets has nothing to start without.
    const none = await input.readGrants().then(
      (grants) => grants.length === 0,
      () => false
    );
    answer = {
      secrets: [],
      notices: none
        ? []
        : [secretsNotDeliveredNotice(error instanceof Error ? error.message : String(error))],
    };
  }
  for (const secret of answer.secrets) input.redactions.add(secret.value);
  const distinct = withoutCaseCollisions(answer.secrets, (secret) => secret.scope.name);
  answer = { secrets: distinct.kept, notices: [...answer.notices, ...distinct.notices] };
  const env: Record<string, string> = {};
  const hidden: HiddenSecret[] = [];
  const files: string[] = [];
  let filesDir: string | null = null;
  try {
    for (const secret of answer.secrets) {
      const { scope } = secret;
      if (scope.delivery === 'hidden') hidden.push({ ...secret, scope });
      else if (scope.delivery === 'env') env[scope.name] = secret.value;
      else {
        // The watcher opened it only for its own controller, so this is that controller's id, not one Switch named.
        filesDir ??= await createSessionSecretsDir(scope.controllerId, input.sessionId);
        await writeSessionSecretFile(filesDir, scope.name, secret.value);
        files.push(scope.name);
      }
    }
  } catch (error) {
    // The caller learns of the folder only from what this returns.
    if (filesDir !== null) await removeSessionSecretsAt(filesDir);
    throw error;
  }
  if (answer.secrets.length > 0)
    await keepDeliveredAt(
      input.root,
      answer.secrets.map((secret) => secret.grantId),
      input.now
    );
  for (const notice of answer.notices) input.notices.raise(notice);
  return {
    env,
    hidden,
    filesDir,
    context: [
      ...(filesDir === null
        ? []
        : [
            `Secrets your owner gave you as files are in ${filesDir} (also $SWITCH_SECRETS_DIR): ${files.join(', ')}. Read one only when a task needs it, and never post, print or copy its value.`,
          ]),
      ...answer.notices,
    ],
  };
}
