import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import {
  RENEWAL_CHECK_MS,
  RENEWAL_RETRY_MS,
  type SessionProbe,
  SessionRenewalService,
  sessionClaims,
} from './session-renewal-service';

const HOUR = 60 * 60_000;
const START = Date.UTC(2026, 11, 1, 9, 0, 0);

/** A session cookie issued at `issuedAt` that expires at `expiresAt` (ms). */
function jwt(issuedAt: number, expiresAt: number): string {
  const payload = Buffer.from(
    JSON.stringify({ iat: issuedAt / 1000, exp: expiresAt / 1000 })
  ).toString('base64url');
  return `header.${payload}.signature`;
}

function server(id: string, patch: Partial<SwitchServer> = {}): SwitchServer {
  return {
    id,
    name: id,
    url: `https://${id}.example.invalid`,
    dashboardUrl: null,
    managed: false,
    managementKind: null,
    sshHost: null,
    createdAt: '',
    updatedAt: '',
    ...patch,
  };
}

function harness(servers: SwitchServer[]) {
  const sessions = new Map<string, string>();
  const deps = {
    listServers: vi.fn(async () => servers),
    readSession: vi.fn(async (serverId: string) => sessions.get(serverId) ?? null),
    /** By default the server renews for another day from now. */
    renew: vi.fn(async (target: SwitchServer, _current: string): Promise<string | null> => {
      const fresh = jwt(Date.now(), Date.now() + 24 * HOUR);
      sessions.set(target.id, fresh);
      return fresh;
    }),
    probe: vi.fn(async (_target: SwitchServer): Promise<SessionProbe> => 'signed_in'),
    sessionEnded: vi.fn(),
    now: () => Date.now(),
    log: { info: vi.fn(), warn: vi.fn(), error: vi.fn() },
  };
  const service = new SessionRenewalService(deps);
  return { service, deps, sessions };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(START);
});

afterEach(() => {
  vi.useRealTimers();
});

describe('sessionClaims', () => {
  it('reads when a session was issued and when it expires', () => {
    expect(sessionClaims(jwt(START, START + 24 * HOUR))).toEqual({
      issuedAt: START,
      expiresAt: START + 24 * HOUR,
    });
    expect(sessionClaims('not-a-jwt')).toBeNull();
  });
});

describe('renewing sessions in the background', () => {
  it('renews a session once it is an hour old, with nothing else calling the server', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START, START + 24 * HOUR));

    service.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(deps.renew).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(HOUR);
    expect(deps.renew).toHaveBeenCalledOnce();
    expect(deps.renew.mock.calls[0]![0].id).toBe('cloud');

    // A day of an idle, open Console never lets the session near its expiry.
    await vi.advanceTimersByTimeAsync(24 * HOUR);
    const left = sessionClaims(sessions.get('cloud')!)!.expiresAt - Date.now();
    expect(left).toBeGreaterThan(22 * HOUR);
    expect(deps.sessionEnded).not.toHaveBeenCalled();
    service.stop();
  });

  it('leaves alone a server that is not signed in, and one Console runs itself', async () => {
    const { service, deps, sessions } = harness([
      server('signed-out'),
      server('local', { managed: true, managementKind: 'local' }),
    ]);
    sessions.set('local', jwt(START - 5 * HOUR, START + 19 * HOUR));

    service.start();
    await vi.advanceTimersByTimeAsync(0);

    expect(deps.renew).not.toHaveBeenCalled();
    expect(deps.readSession).not.toHaveBeenCalledWith('local');
    service.stop();
  });

  it('renews at once when the computer wakes, rather than on the next tick', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START, START + 24 * HOUR));
    service.start();
    await vi.advanceTimersByTimeAsync(0);

    // Asleep for ten hours: the clock moves, the timers do not.
    vi.setSystemTime(START + 10 * HOUR);
    await service.checkNow();

    expect(deps.renew).toHaveBeenCalledOnce();
    service.stop();
  });

  it('says so when the session expired while Console could not renew it, once', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START - 30 * HOUR, START - 6 * HOUR));

    service.start();
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(RENEWAL_CHECK_MS * 3);

    expect(deps.renew).not.toHaveBeenCalled();
    expect(deps.sessionEnded).toHaveBeenCalledExactlyOnceWith('cloud');
    expect(deps.log.warn).toHaveBeenCalledWith(
      expect.stringContaining('sign in again'),
      expect.objectContaining({ errorCode: 'session_expired', serverId: 'cloud' })
    );
    service.stop();
  });

  it('says so when the server refuses the renewal', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START - 2 * HOUR, START + 22 * HOUR));
    deps.renew.mockResolvedValue(null);
    deps.probe.mockResolvedValue('signed_out');

    service.start();
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(RENEWAL_CHECK_MS);

    expect(deps.sessionEnded).toHaveBeenCalledExactlyOnceWith('cloud');
    expect(deps.renew).toHaveBeenCalledOnce();
    expect(deps.log.warn).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ errorCode: 'renewal_refused' })
    );
    service.stop();
  });

  it('tries a server it could not reach again a minute later, not fifteen', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START - 23.5 * HOUR, START + 0.5 * HOUR));
    deps.renew.mockResolvedValueOnce(null);
    deps.probe.mockResolvedValueOnce('unreachable');

    service.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(deps.renew).toHaveBeenCalledOnce();
    expect(deps.sessionEnded).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(RENEWAL_RETRY_MS);
    expect(deps.renew).toHaveBeenCalledTimes(2);
    service.stop();
  });

  it.each(['signed_in', 'refused'] as const)(
    'tries a server that answers but will not renew again on the usual tick, and says so once (%s)',
    async (probe) => {
      const { service, deps, sessions } = harness([server('cloud')]);
      sessions.set('cloud', jwt(START - 2 * HOUR, START + 22 * HOUR));
      deps.renew.mockResolvedValue(null);
      deps.probe.mockResolvedValue(probe);

      service.start();
      await vi.advanceTimersByTimeAsync(0);
      expect(deps.renew).toHaveBeenCalledOnce();

      await vi.advanceTimersByTimeAsync(RENEWAL_CHECK_MS - 1);
      expect(deps.renew).toHaveBeenCalledOnce();
      await vi.advanceTimersByTimeAsync(1);
      expect(deps.renew).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(RENEWAL_CHECK_MS * 2);
      expect(deps.renew).toHaveBeenCalledTimes(4);
      const declined = deps.log.warn.mock.calls.filter(
        ([, fields]) => fields.errorCode === 'renewal_declined'
      );
      expect(declined).toHaveLength(1);
      expect(declined[0]![1]).toMatchObject({ serverId: 'cloud', probe });
      expect(deps.sessionEnded).not.toHaveBeenCalled();

      // A new session that is refused too is said again.
      sessions.set('cloud', jwt(Date.now() - 2 * HOUR, Date.now() + 22 * HOUR));
      await vi.advanceTimersByTimeAsync(RENEWAL_CHECK_MS);
      expect(
        deps.log.warn.mock.calls.filter(([, fields]) => fields.errorCode === 'renewal_declined')
      ).toHaveLength(2);
      service.stop();
    }
  );

  it('stops renewing a session the server will not extend, and reports it when it ends', async () => {
    // The last day of a sign-in: every renewal ends at the same moment.
    const limit = START + 20 * HOUR;
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START - 2 * HOUR, limit));
    deps.renew.mockImplementation(async (target) => {
      const capped = jwt(Date.now(), limit);
      sessions.set(target.id, capped);
      return capped;
    });

    service.start();
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(5 * HOUR);
    expect(deps.renew).toHaveBeenCalledOnce();
    expect(deps.log.info).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ event: 'session_renewal_capped' })
    );

    await vi.advanceTimersByTimeAsync(16 * HOUR);
    expect(deps.sessionEnded).toHaveBeenCalledExactlyOnceWith('cloud');
    service.stop();
  });

  it('looks again after a new sign-in replaces a session it gave up on', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START - 30 * HOUR, START - 6 * HOUR));
    service.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(deps.sessionEnded).toHaveBeenCalledOnce();

    sessions.set('cloud', jwt(Date.now(), Date.now() + 24 * HOUR));
    await vi.advanceTimersByTimeAsync(HOUR + RENEWAL_CHECK_MS);

    expect(deps.renew).toHaveBeenCalledOnce();
    service.stop();
  });

  it('does nothing once stopped', async () => {
    const { service, deps, sessions } = harness([server('cloud')]);
    sessions.set('cloud', jwt(START, START + 24 * HOUR));
    service.start();
    await vi.advanceTimersByTimeAsync(0);
    service.stop();

    await vi.advanceTimersByTimeAsync(3 * HOUR);
    await service.checkNow();

    expect(deps.renew).not.toHaveBeenCalled();
  });
});
