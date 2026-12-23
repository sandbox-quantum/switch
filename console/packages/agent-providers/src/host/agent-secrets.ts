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
 * secrets, and the session says so. A host with no opener (one the agent
 * controller runs detached, or one whose controller is too old to open
 * secrets over its hub) cannot open a secret, and a session of an agent
 * given some says that instead.
 *
 * A secret given while a session runs reaches it at the watcher's next
 * grants check (`SecretLeases.recheck`, or at once when the agent lists its
 * secrets): written as a file into the session's secrets folder, which every
 * session the watcher can open secrets for is started with, and leased like
 * one delivered at launch.
 */

/**
 * Opens one sealed secret with this machine's key, for the controller and
 * agent the controller itself runs, never for ones Switch names: in the
 * controller's process, or by the controller over its hub. Rejects, saying
 * why without the value, when it does not open. `controllerId` is that
 * controller's own id, which its secret files are kept under.
 */
export type SecretOpener = ((grant: {
  scope: SecretScope;
  sealed: SealedLogin;
}) => Promise<string>) & {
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

export const secretScopeSchema: z.ZodType<SecretScope> = z.strictObject({
  controllerId: z.string(),
  agentId: z.string(),
  secretId: z.string(),
  name: z.string(),
  delivery: z.enum(['env', 'file']),
  expiresAt: z.string().nullable(),
});

/** A secret as the session host is handed it. */
export const deliveredSecretSchema = z.object({
  grantId: z.string().min(1),
  scope: secretScopeSchema,
  value: z.string().min(1),
});
export type DeliveredSecret = z.infer<typeof deliveredSecretSchema>;

/** The watcher's answer to a session host's `agent-secrets` ask. */
export const agentSecretsAnswerSchema = z.object({
  /**
   * The watcher's own controller, whose folder the session keeps its file
   * secrets in, never one Switch named; null where it cannot open secrets.
   */
  controllerId: z.string().nullable(),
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

function nameOf(grant: RawGrant): string {
  const scope = secretScopeSchema.safeParse(grant.scope);
  return scope.success ? scope.data.name : grant.grant_id;
}

function namesOf(grants: RawGrant[]): string {
  return grants.map(nameOf).join(', ');
}

/** A grant at one revision, as a session is offered it. */
function offerKey(grant: { grant_id: string; revision: number }): string {
  return `${grant.grant_id}@${grant.revision}`;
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
  }
}

/** A secret delivered into a running session, at the revision read for it. */
export type LeasedSecret = {
  grantId: string;
  revision: number;
  scope: SecretScope;
  lease: SecretLease;
};

/** What `SecretLeases.recheck` hands its `deliver`: grants a running session was not offered yet. */
export type LiveOffer = {
  sessionId: string;
  /** The grants added since the session was last offered any. */
  added: RawGrant[];
  /** Every grant Switch lists for the agent now. */
  grants: RawGrant[];
  /** When the grants were read, taken before the read. */
  readAt: SecretInstant;
  /**
   * Whether the host this offer was made to still runs the session: false
   * once a new host of it has been delivered to, which is offered the grants
   * itself. Nothing is sent once it is false.
   */
  current: () => boolean;
};

/**
 * The secrets each running session of an agent was delivered, held by its
 * watcher from the moment it answers a session's host until that host is
 * gone, and checked against Switch's grants every `GRANTS_CHECK_MS`.
 */
export class SecretLeases {
  private readonly sessions = new Map<string, LeasedSecret[]>();
  /** Per session, every grant (`offerKey`) it was offered, delivered or not, so none is offered twice. */
  private readonly offered = new Map<string, Set<string>>();
  /** Sessions found holding a secret they may no longer use, until their host is gone. */
  private readonly ending = new Set<string>();

  get size(): number {
    return this.sessions.size + this.ending.size;
  }

  /** Forgets what an earlier host of `sessionId` held: a new one holds nothing until it is delivered to. */
  forget(sessionId: string): void {
    this.sessions.delete(sessionId);
    this.offered.delete(sessionId);
    this.ending.delete(sessionId);
  }

  /**
   * What `sessionId`'s host was delivered as it started, and every grant it
   * was offered then; it is offered the grants added later while it runs.
   */
  hold(sessionId: string, secrets: LeasedSecret[], offered: string[]): void {
    this.ending.delete(sessionId);
    this.sessions.set(sessionId, secrets);
    this.offered.set(sessionId, new Set(offered));
  }

  /**
   * Checks every held secret against the agent's grants as `read` returns
   * them: a grant gone or at another revision was revoked or changed, and one
   * still there is confirmed. A read that fails confirms nothing, so a
   * session Switch cannot confirm for an hour is ended too, as is one past
   * its secret's expiry. Sessions whose host is no longer `live` are
   * forgotten first, and nothing is read when no running session is held.
   *
   * A session not ended is offered, through `deliver`, the grants added
   * since it was last offered any, and holds what `deliver` returns. One
   * `deliver` throws for is offered them again at the next check.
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
    deliver: (offer: LiveOffer) => Promise<LeasedSecret[]>;
  }): Promise<Map<string, string[]>> {
    for (const sessionId of [...this.sessions.keys()])
      if (!input.live(sessionId)) {
        this.sessions.delete(sessionId);
        this.offered.delete(sessionId);
      }
    for (const sessionId of [...this.ending])
      if (!input.live(sessionId)) this.ending.delete(sessionId);
    const ended = new Map<string, string[]>([...this.ending].map((sessionId) => [sessionId, []]));
    if (this.sessions.size === 0) return ended;
    const before = new Map(this.sessions);
    const readAt = input.now();
    let grants: RawGrant[] | null = null;
    try {
      grants = await input.read();
    } catch (error) {
      console.warn(
        `Could not recheck this agent's secret grants with Switch: ${error instanceof Error ? error.message : String(error)}. A session keeps its secrets for an hour after Switch last confirmed them.`
      );
    }
    const revisions =
      grants === null ? null : new Map(grants.map((grant) => [grant.grant_id, grant.revision]));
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
        if (grants !== null) await this.offer(sessionId, kept, grants, readAt, input.deliver);
        continue;
      }
      this.sessions.delete(sessionId);
      this.offered.delete(sessionId);
      this.ending.add(sessionId);
      ended.set(sessionId, notices);
    }
    return ended;
  }

  private async offer(
    sessionId: string,
    kept: LeasedSecret[],
    grants: RawGrant[],
    readAt: SecretInstant,
    deliver: (offer: LiveOffer) => Promise<LeasedSecret[]>
  ): Promise<void> {
    const offered = this.offered.get(sessionId) ?? new Set<string>();
    this.offered.set(sessionId, offered);
    const added = grants.filter((grant) => !offered.has(offerKey(grant)));
    if (added.length === 0) return;
    for (const grant of added) offered.add(offerKey(grant));
    let delivered: LeasedSecret[];
    try {
      delivered = await deliver({
        sessionId,
        added,
        grants,
        readAt,
        current: () => this.sessions.get(sessionId) === kept,
      });
    } catch (error) {
      for (const grant of added) offered.delete(offerKey(grant));
      console.warn(
        `Could not deliver ${namesOf(added)} to running session ${sessionId}: ${error instanceof Error ? error.message : String(error)}. It is tried again at the next check.`
      );
      return;
    }
    // A new host of the session, delivered to meanwhile, holds what its own delivery gave it.
    if (this.sessions.get(sessionId) === kept)
      this.sessions.set(sessionId, [...kept, ...delivered]);
  }
}

function secretEndedNotice(name: string, why: string): string {
  return `This session was stopped because it holds the secret ${name} and ${why}. Its next start gets the agent's secrets as they are then.`;
}

type OpenedSecret = DeliveredSecret & { revision: number; lease: SecretLease };

/**
 * Opens each of `grants` as read at `readAt`, adding its value to `redact`
 * before anything else uses it. One that does not open, or may no longer be
 * used, is left out and a notice says why.
 */
async function openGrants(
  grants: RawGrant[],
  readAt: SecretInstant,
  openSecret: SecretOpener,
  redact: (value: string) => void
): Promise<{ opened: OpenedSecret[]; notices: string[] }> {
  const opened: OpenedSecret[] = [];
  const notices: string[] = [];
  for (const grant of grants) {
    try {
      const scope = secretScopeSchema.parse(grant.scope);
      const lease = {
        heldSince: readAt,
        lastConfirmedMono: readAt.mono,
      };
      const ended = leaseEndedWhy(lease, scope, readAt);
      if (ended !== null) throw new Error(ended);
      const sealed = sealedLoginSchema.parse(grant.sealed);
      const value = await openSecret({ scope, sealed });
      redact(value);
      opened.push({ grantId: grant.grant_id, revision: grant.revision, scope, value, lease });
    } catch (error) {
      const reason =
        error instanceof z.ZodError
          ? 'Switch sent it malformed'
          : error instanceof Error
            ? error.message
            : String(error);
      notices.push(
        `The secret ${nameOf(grant)} was not delivered to this session: ${reason.replace(/\.$/, '')}.`
      );
    }
  }
  return { opened, notices };
}

function leasedOf(opened: OpenedSecret[]): LeasedSecret[] {
  return opened.map(({ grantId, revision, scope, lease }) => ({ grantId, revision, scope, lease }));
}

/**
 * The secrets for one session start. Every value is added to `redactions`
 * as it is opened, before the delivery is recorded or anything is answered.
 * What is delivered is held in `leases` before the answer is returned, so no
 * delivered secret goes unchecked, and a session this machine can open
 * secrets for is held even with none, so it is given those added later.
 */
export async function deliverAgentSecrets(input: {
  endpoint: ServiceEndpoint;
  sessionId: string;
  /** Null where this process holds no sealing key. */
  openSecret: SecretOpener | null;
  redactions: Redactions;
  leases: SecretLeases;
  now: () => SecretInstant;
  fetch: typeof fetch;
}): Promise<AgentSecretsAnswer> {
  // A new host of the session holds nothing its last host was delivered until this delivery says so.
  input.leases.forget(input.sessionId);
  const controllerId = input.openSecret?.controllerId ?? null;
  /** Holds the session, with nothing delivered: it is offered every grant at the next check. */
  const holdEmpty = () => {
    if (input.openSecret !== null) input.leases.hold(input.sessionId, [], []);
  };
  // Before the read, so a lease is never thought confirmed later than Switch confirmed it.
  const readAt = input.now();
  let grants: RawGrant[];
  try {
    grants = await readSecretGrants(input.endpoint, input.fetch);
  } catch (error) {
    holdEmpty();
    return {
      controllerId,
      secrets: [],
      notices: [secretsNotDeliveredNotice(error instanceof Error ? error.message : String(error))],
    };
  }
  if (grants.length === 0) {
    holdEmpty();
    return { controllerId, secrets: [], notices: [] };
  }
  if (input.openSecret === null)
    return {
      controllerId,
      secrets: [],
      notices: [
        `This session started without its agent's secrets (${namesOf(grants)}): this machine runs it where secrets cannot be opened yet.`,
      ],
    };
  const distinct = withoutCaseCollisions(grants, (grant) => {
    const scope = secretScopeSchema.safeParse(grant.scope);
    return scope.success ? scope.data.name : null;
  });
  const { opened, notices } = await openGrants(distinct.kept, readAt, input.openSecret, (value) =>
    input.redactions.add(value)
  );
  notices.unshift(...distinct.notices);
  if (opened.length > 0)
    try {
      await recordSecretDeliveries(
        input.endpoint,
        input.sessionId,
        opened.map((secret) => ({ grant_id: secret.grantId, revision: secret.revision })),
        input.fetch
      );
    } catch (error) {
      holdEmpty();
      return {
        controllerId,
        secrets: [],
        notices: [
          ...notices,
          secretsNotDeliveredNotice(error instanceof Error ? error.message : String(error)),
        ],
      };
    }
  // Every grant read was offered, the ones not delivered included: none is offered twice.
  input.leases.hold(input.sessionId, leasedOf(opened), grants.map(offerKey));
  return {
    controllerId,
    secrets: opened.map(({ grantId, scope, value }) => ({ grantId, scope, value })),
    notices,
  };
}

/** What the session and the agent in it are told when a secret reaches it while it runs. */
export function liveSecretNotice(name: string): string {
  return `${name} is now available in $SWITCH_SECRETS_DIR/${name}.`;
}

/** A request the watcher sends a running session's host for a secret added while it runs. */
export type LiveSecretRequest =
  | { type: 'agent-secret'; secret: DeliveredSecret }
  | { type: 'notice'; message: string };

/**
 * Delivers into a running session the grants added since it started
 * (`LiveOffer`): opened as at launch, each value redacted before anything
 * else uses it, recorded with Switch, and only then sent to the session's
 * host, which writes it into the session's secrets folder. A variable cannot
 * be added to a running process, so every one arrives as a file; the
 * session's next start gets those meant as variables as variables.
 *
 * Returns what the session holds now, a secret whose sending failed
 * included: its host may have written it, so it is leased all the same.
 * Sends nothing once `offer.current()` is false, so a host started since
 * never gets a secret leased to the one before it; `send` checks it again
 * just before each message goes.
 * Throws when the delivery could not be recorded, before anything is sent.
 */
export async function deliverLiveSecrets(
  offer: LiveOffer,
  input: {
    endpoint: ServiceEndpoint;
    openSecret: SecretOpener;
    redact: (value: string) => void;
    send: (request: LiveSecretRequest) => Promise<unknown>;
    fetch: typeof fetch;
  }
): Promise<LeasedSecret[]> {
  const distinct = withoutCaseCollisions(offer.grants, (grant) => {
    const scope = secretScopeSchema.safeParse(grant.scope);
    return scope.success ? scope.data.name : null;
  });
  const distinctIds = new Set(distinct.kept.map((grant) => grant.grant_id));
  const kept = offer.added.filter((grant) => distinctIds.has(grant.grant_id));
  const { opened, notices } = await openGrants(kept, offer.readAt, input.openSecret, input.redact);
  for (const grant of offer.added)
    if (!kept.includes(grant))
      notices.push(
        `The secret ${nameOf(grant)} was not delivered to this session: another of the agent's secrets has the same name but for case. Rename one of them in Switch Console.`
      );
  if (opened.length > 0)
    await recordSecretDeliveries(
      input.endpoint,
      offer.sessionId,
      opened.map((secret) => ({ grant_id: secret.grantId, revision: secret.revision })),
      input.fetch
    );
  if (!offer.current()) {
    console.warn(
      `Not handing running session ${offer.sessionId} ${namesOf(offer.added)}: its host changed while the delivery was recorded, and the new one is offered them itself.`
    );
    return [];
  }
  const said = (what: string) => (error: unknown) =>
    console.warn(
      `Could not ${what} running session ${offer.sessionId}: ${error instanceof Error ? error.message : String(error)}`
    );
  for (const { grantId, scope, value } of opened)
    await input
      .send({ type: 'agent-secret', secret: { grantId, scope, value } })
      .catch(said(`hand the secret ${scope.name} to`));
  for (const message of notices)
    await input.send({ type: 'notice', message }).catch(said('show a secret notice in'));
  return leasedOf(opened);
}

/** A session's secrets as its host starts it. */
export type SessionSecrets = {
  env: Record<string, string>;
  /** The session's private folder of file secrets; null when it has none. */
  filesDir: string | null;
  /** What the agent is told with its context: where its file secrets are, and any notice. */
  context: string[];
};

/**
 * The session host's half: asks its parent for the session's secrets, adds
 * each value to `redactions` before anything else uses it and writes the
 * file ones into the session's private folder. A parent that cannot answer
 * (no room watcher runs for the agent, say) starts the session without them,
 * and it says so unless `readGrants` shows the agent has none. Removing the
 * folder is the caller's, when the session ends.
 */
export async function receiveSessionSecrets(input: {
  sessionId: string;
  ask: (ask: HostAsk) => Promise<unknown>;
  /** The agent's secret grants as Switch lists them, sealed; never opened here. */
  readGrants: () => Promise<unknown[]>;
  redactions: Redactions;
  notices: ServiceNotices;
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
      controllerId: null,
      secrets: [],
      notices: none
        ? []
        : [secretsNotDeliveredNotice(error instanceof Error ? error.message : String(error))],
    };
  }
  for (const secret of answer.secrets) input.redactions.add(secret.value);
  const distinct = withoutCaseCollisions(answer.secrets, (secret) => secret.scope.name);
  answer = { ...answer, secrets: distinct.kept, notices: [...answer.notices, ...distinct.notices] };
  const env: Record<string, string> = {};
  const files: string[] = [];
  let filesDir: string | null = null;
  try {
    // Made even with no file secret, so one given while the session runs has a folder the agent already knows.
    if (answer.controllerId !== null)
      filesDir = await createSessionSecretsDir(answer.controllerId, input.sessionId);
    for (const secret of answer.secrets) {
      const { scope } = secret;
      if (scope.delivery === 'env') env[scope.name] = secret.value;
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
  for (const notice of answer.notices) input.notices.raise(notice);
  return {
    env,
    filesDir,
    context: [
      ...(filesDir === null
        ? []
        : [
            (files.length > 0
              ? `Secrets your owner gave you as files are in ${filesDir} (also $SWITCH_SECRETS_DIR): ${files.join(', ')}.`
              : `Your folder for secrets your owner gives you as files is ${filesDir} (also $SWITCH_SECRETS_DIR).`) +
              ` One your owner gives you while this session runs appears there too, as a file named after it, within about half a minute: never ask them to reset the session for it. Read one only when a task needs it, and never post, print or copy its value.`,
          ]),
      ...answer.notices,
    ],
  };
}
