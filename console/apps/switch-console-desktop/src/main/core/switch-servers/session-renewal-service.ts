import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

/** How often every signed-in server's session is looked at. */
export const RENEWAL_CHECK_MS = 15 * 60_000;
/** The next look after one that could not reach a server, or could not run. */
export const RENEWAL_RETRY_MS = 60_000;
/**
 * A session is renewed once it is this old (or half its lifetime, if that is
 * shorter). Switch's sessions last a day and cannot renew themselves once
 * expired, so keeping each one nearly new is what lets a Mac sleep, or Console
 * stay quit, for most of a day and still come back signed in. A renewal is one
 * small request, so once an hour per server costs nothing.
 */
export const RENEW_AFTER_MS = 60 * 60_000;
/** For a session that does not say when it was issued: renew within this of its expiry. */
const RENEW_WITHIN_MS_UNDATED = 12 * 60 * 60_000;

/**
 * What asking the server about a session found, after a renewal did not
 * happen: `refused` when it answered with an error other than 401,
 * `unreachable` when it did not answer.
 */
export type SessionProbe = 'signed_in' | 'signed_out' | 'refused' | 'unreachable';

export type SessionRenewalLog = {
  info: (message: string, fields: Record<string, unknown>) => void;
  warn: (message: string, fields: Record<string, unknown>) => void;
  error: (message: string, fields: Record<string, unknown>) => void;
};

export type SessionRenewalDeps = {
  listServers: () => Promise<SwitchServer[]>;
  /** The stored session cookie (a JWT), or null when not signed in. */
  readSession: (serverId: string) => Promise<string | null>;
  /** Exchange the session for a fresh one, storing it; null when that did not happen. */
  renew: (server: SwitchServer, jwt: string) => Promise<string | null>;
  /** Ask the server whether the session still stands. */
  probe: (server: SwitchServer) => Promise<SessionProbe>;
  /** Tell the window to check the server's sign-in again, so a dead session reads as signed out. */
  sessionEnded: (serverId: string) => void;
  now: () => number;
  log: SessionRenewalLog;
};

type Claims = { expiresAt: number; issuedAt: number | null };

/** `exp` and `iat` (as ms) from a JWT, unverified: only used to decide when to renew. */
export function sessionClaims(jwt: string): Claims | null {
  const parts = jwt.split('.');
  if (parts.length !== 3) return null;
  try {
    const payload = JSON.parse(Buffer.from(parts[1]!, 'base64url').toString('utf8')) as {
      exp?: unknown;
      iat?: unknown;
    };
    if (typeof payload.exp !== 'number') return null;
    return {
      expiresAt: payload.exp * 1000,
      issuedAt: typeof payload.iat === 'number' ? payload.iat * 1000 : null,
    };
  } catch {
    return null;
  }
}

function renewalDue(claims: Claims, now: number): boolean {
  if (claims.issuedAt === null) return claims.expiresAt - now <= RENEW_WITHIN_MS_UNDATED;
  const lifetime = claims.expiresAt - claims.issuedAt;
  return now - claims.issuedAt >= Math.min(RENEW_AFTER_MS, lifetime / 2);
}

type Outcome = 'settled' | 'retry';

/**
 * Keeps every signed-in Switch server's session renewed in the background,
 * rather than only when a call happens to be made in its last hour.
 *
 * Looked at on a timer, at start and when the computer wakes (`checkNow`). A
 * session that cannot be renewed is not left to fail quietly: when the server
 * refuses it, or it expired while Console could not reach it (asleep, quit),
 * the window is told to check the sign-in, which shows the server as signed
 * out and asks for a sign-in. A server that cannot be reached is tried again
 * a minute later, while the session still has time. One that answers but will
 * not renew the session is tried again on the usual tick, and said once for
 * that session.
 *
 * Servers Console runs itself are left alone: it holds their admin password
 * and signs them in again silently whenever their session is gone.
 */
export class SessionRenewalService {
  private timer: ReturnType<typeof setTimeout> | null = null;
  private running: Promise<void> | null = null;
  private started = false;
  /** The session last found dead, per server, so it is reported once rather than on every look. */
  private readonly ended = new Map<string, string>();
  /**
   * A session renewed to no later expiry than it had: the server's limit on how
   * long one sign-in lasts. Not renewed again; it ends when that limit comes.
   */
  private readonly capped = new Map<string, string>();
  /** The session a reachable server last would not renew, per server, so it is said once. */
  private readonly declined = new Map<string, string>();

  constructor(private readonly deps: SessionRenewalDeps) {}

  start(): void {
    if (this.started) return;
    this.started = true;
    void this.checkNow();
  }

  stop(): void {
    this.started = false;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }

  /** Look at every server now; a look already under way answers for this one. */
  checkNow(): Promise<void> {
    if (!this.started) return Promise.resolve();
    this.running ??= this.checkAll().finally(() => {
      this.running = null;
    });
    return this.running;
  }

  private async checkAll(): Promise<void> {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    let retry = false;
    try {
      const servers = (await this.deps.listServers()).filter((server) => !server.managed);
      const known = new Set(servers.map((server) => server.id));
      for (const map of [this.ended, this.capped, this.declined]) {
        for (const serverId of [...map.keys()]) if (!known.has(serverId)) map.delete(serverId);
      }
      const outcomes = await Promise.all(
        servers.map((server) =>
          this.checkOne(server).catch((error: unknown): Outcome => {
            this.deps.log.error('Could not renew a Switch session; trying again shortly', {
              event: 'session_renewal_failed',
              stage: 'check',
              serverId: server.id,
              error: error instanceof Error ? error.message : String(error),
            });
            return 'retry';
          })
        )
      );
      retry = outcomes.includes('retry');
    } catch (error) {
      this.deps.log.error('Could not list the servers whose sessions to renew', {
        event: 'session_renewal_failed',
        stage: 'list',
        error: error instanceof Error ? error.message : String(error),
      });
      retry = true;
    }
    if (this.started) {
      this.timer = setTimeout(
        () => void this.checkNow(),
        retry ? RENEWAL_RETRY_MS : RENEWAL_CHECK_MS
      );
    }
  }

  private async checkOne(server: SwitchServer): Promise<Outcome> {
    const jwt = await this.deps.readSession(server.id);
    if (jwt === null) {
      this.ended.delete(server.id);
      this.capped.delete(server.id);
      this.declined.delete(server.id);
      return 'settled';
    }
    if (this.ended.get(server.id) === jwt) return 'settled';
    const claims = sessionClaims(jwt);
    if (claims === null) return 'settled';
    const now = this.deps.now();
    if (now >= claims.expiresAt) {
      this.end(server, jwt, 'session_expired');
      return 'settled';
    }
    if (this.capped.get(server.id) === jwt || !renewalDue(claims, now)) return 'settled';

    const renewed = await this.deps.renew(server, jwt);
    if (renewed !== null) {
      this.declined.delete(server.id);
      const next = sessionClaims(renewed);
      if (next !== null && next.expiresAt <= claims.expiresAt) {
        this.capped.set(server.id, renewed);
        this.deps.log.info(
          'This Switch sign-in has reached its limit and will end; sign in again then',
          {
            event: 'session_renewal_capped',
            serverId: server.id,
            endsAt: new Date(next.expiresAt).toISOString(),
          }
        );
      }
      return 'settled';
    }

    const probe = await this.deps.probe(server);
    if (probe === 'signed_out') {
      this.end(server, jwt, 'renewal_refused');
      return 'settled';
    }
    if (probe === 'unreachable') return 'retry';
    if (this.declined.get(server.id) !== jwt) {
      this.declined.set(server.id, jwt);
      this.deps.log.warn(
        'This Switch server would not renew its session; trying again on the regular check while it lasts',
        {
          event: 'session_renewal_failed',
          stage: 'renew',
          errorCode: 'renewal_declined',
          probe,
          serverId: server.id,
          retryInMs: RENEWAL_CHECK_MS,
          endsAt: new Date(claims.expiresAt).toISOString(),
        }
      );
    }
    return 'settled';
  }

  private end(server: SwitchServer, jwt: string, errorCode: string): void {
    this.ended.set(server.id, jwt);
    this.deps.log.warn('A Switch session ended before it could be renewed; sign in again', {
      event: 'session_renewal_failed',
      stage: 'renew',
      errorCode,
      serverId: server.id,
    });
    this.deps.sessionEnded(server.id);
  }
}
