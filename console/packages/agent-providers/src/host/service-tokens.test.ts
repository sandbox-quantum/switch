import { afterEach, describe, expect, it, vi } from 'vitest';
import { Redactions } from './redaction';
import {
  type IssuedServiceToken,
  issueServiceToken,
  type ServiceGrant,
  type ServiceRefusal,
} from './service-access';
import {
  AgentServiceTokens,
  GRANT_CHECK_MS,
  REFRESH_BEFORE_MS,
  REJECTION_WINDOW_MS,
} from './service-tokens';

const HOUR = 60 * 60_000;
const ENDPOINT = { endpoint: 'https://switch.test', token: 'agent-key', agentId: 'agent' };

function grant(service: string, revision: number): ServiceGrant {
  return {
    service,
    access: 'write',
    tool_mode: 'deny',
    tools: [],
    listed_tools: null,
    vendor_read_only: false,
    withheld_tools: [],
    resources: {},
    revision,
    skill: null,
    mcp_servers: [],
    cli_tools: [],
  };
}

function tokens(outcomes: (IssuedServiceToken | ServiceRefusal | Error)[]) {
  let now = 1_000_000;
  const issue = vi.fn(async () => {
    const next = outcomes.shift();
    if (!next) throw new Error('no outcome left');
    if (next instanceof Error) throw next;
    return next;
  });
  const readGrants = vi.fn(async (): Promise<ServiceGrant[]> => {
    throw new Error('grants not expected');
  });
  const redactions = new Redactions();
  const service = new AgentServiceTokens({
    endpoint: ENDPOINT,
    redactions,
    now: () => now,
    issue,
    readGrants,
  });
  return {
    service,
    issue,
    readGrants,
    redactions,
    at: () => now,
    advance: (ms: number) => {
      now += ms;
    },
  };
}

afterEach(() => vi.restoreAllMocks());

describe('AgentServiceTokens', () => {
  it('hands out one token until five minutes before it expires, then asks again', async () => {
    const t = tokens([]);
    const first = {
      token: 'synthetic-one',
      expiresAt: t.at() + HOUR,
      useUntil: t.at() + HOUR,
      grantRevision: null,
      missingRepositories: [],
    };
    const second = {
      token: 'synthetic-two',
      expiresAt: t.at() + 2 * HOUR,
      useUntil: t.at() + 2 * HOUR,
      grantRevision: null,
      missingRepositories: [],
    };
    t.issue.mockResolvedValueOnce(first).mockResolvedValueOnce(second);
    expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-one' });
    t.advance(HOUR - REFRESH_BEFORE_MS - 1);
    expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-one' });
    t.advance(2);
    expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-two' });
    expect(t.issue).toHaveBeenCalledTimes(2);
    expect(t.issue).toHaveBeenCalledWith(ENDPOINT, 'github');
    expect(t.redactions.text('synthetic-one synthetic-two')).toBe('[REDACTED] [REDACTED]');
  });

  it('asks again by use_until, an hour at most, however long the token lives', async () => {
    const t = tokens([]);
    t.issue
      .mockResolvedValueOnce({
        token: 'synthetic-day-long',
        expiresAt: t.at() + 24 * HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      })
      .mockResolvedValueOnce({
        token: 'synthetic-day-long',
        expiresAt: t.at() + 24 * HOUR,
        useUntil: t.at() + 2 * HOUR,
        grantRevision: null,
        missingRepositories: [],
      });
    await t.service.answer('example', null);
    t.advance(HOUR - REFRESH_BEFORE_MS - 1);
    await t.service.answer('example', null);
    expect(t.issue).toHaveBeenCalledTimes(1);
    t.advance(2);
    await t.service.answer('example', null);
    expect(t.issue).toHaveBeenCalledTimes(2);
  });

  it('stops handing out a token past use_until while Switch cannot be reached', async () => {
    const t = tokens([]);
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    t.issue
      .mockResolvedValueOnce({
        token: 'synthetic-day-long',
        expiresAt: t.at() + 24 * HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      })
      .mockRejectedValue(new Error('Switch could not be reached for an example token: offline'));
    await t.service.answer('example', null);
    t.advance(HOUR - 30_000);
    expect(await t.service.answer('example', null)).toMatchObject({
      kind: 'refused',
      code: 'unreachable',
    });
  });

  it('asks Switch once for sessions asking at the same time', async () => {
    const t = tokens([]);
    let release!: (value: IssuedServiceToken) => void;
    t.issue.mockReturnValueOnce(new Promise((resolve) => (release = resolve)));
    const asks = [t.service.answer('github', null), t.service.answer('github', null)];
    release({
      token: 'synthetic-shared',
      expiresAt: t.at() + HOUR,
      useUntil: t.at() + HOUR,
      grantRevision: null,
      missingRepositories: [],
    });
    expect(await Promise.all(asks)).toEqual([
      expect.objectContaining({ token: 'synthetic-shared' }),
      expect.objectContaining({ token: 'synthetic-shared' }),
    ]);
    expect(t.issue).toHaveBeenCalledTimes(1);
  });

  it('replaces a token the service refused, but at most once a minute', async () => {
    const t = tokens([]);
    t.issue
      .mockResolvedValueOnce({
        token: 'synthetic-revoked',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      })
      .mockResolvedValueOnce({
        token: 'synthetic-fresh',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      })
      .mockResolvedValueOnce({
        token: 'synthetic-later',
        expiresAt: t.at() + 2 * HOUR,
        useUntil: t.at() + 2 * HOUR,
        grantRevision: null,
        missingRepositories: [],
      });
    await t.service.answer('github', null);
    expect(await t.service.answer('github', 'synthetic-revoked')).toMatchObject({
      token: 'synthetic-fresh',
    });
    // A report about a token already replaced changes nothing.
    expect(await t.service.answer('github', 'synthetic-revoked')).toMatchObject({
      token: 'synthetic-fresh',
    });
    const again = await t.service.answer('github', 'synthetic-fresh');
    expect(again).toMatchObject({ kind: 'refused', code: 'token_rejected', final: false });
    expect(t.issue).toHaveBeenCalledTimes(2);
    t.advance(REJECTION_WINDOW_MS);
    expect(await t.service.answer('github', 'synthetic-fresh')).toMatchObject({
      token: 'synthetic-later',
    });
    expect(t.issue).toHaveBeenCalledTimes(3);
  });

  it('passes on a refusal that ends the service, and forgets the token', async () => {
    const t = tokens([]);
    t.issue
      .mockResolvedValueOnce({
        token: 'synthetic-one',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      })
      .mockResolvedValueOnce({
        code: 'grant_missing',
        message: 'No GitHub grant.',
        retryable: false,
      })
      .mockResolvedValueOnce({
        token: 'synthetic-regranted',
        expiresAt: t.at() + 2 * HOUR,
        useUntil: t.at() + 2 * HOUR,
        grantRevision: null,
        missingRepositories: [],
      });
    await t.service.answer('github', null);
    t.advance(HOUR - REFRESH_BEFORE_MS + 1);
    expect(await t.service.answer('github', null)).toEqual({
      kind: 'refused',
      code: 'grant_missing',
      message: 'No GitHub grant.',
      final: true,
    });
    expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-regranted' });
  });

  it('keeps handing out a token that still works while Switch cannot renew it', async () => {
    const t = tokens([]);
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    t.issue
      .mockResolvedValueOnce({
        token: 'synthetic-one',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      })
      .mockResolvedValueOnce({ code: 'internal', message: 'GitHub is down.', retryable: true })
      .mockRejectedValueOnce(new Error('Switch could not be reached for a github token: offline'));
    await t.service.answer('github', null);
    t.advance(HOUR - REFRESH_BEFORE_MS + 1);
    expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-one' });
    expect(warn.mock.calls[0]?.[0]).toContain('GitHub is down.');
    t.advance(REFRESH_BEFORE_MS - 30_000);
    expect(await t.service.answer('github', null)).toEqual({
      kind: 'refused',
      code: 'unreachable',
      message: 'Switch could not be reached for a github token: offline',
      final: false,
    });
  });

  describe('a running grant change', () => {
    it('drops a token whose grant has moved on, at the next ask past half a minute', async () => {
      const t = tokens([]);
      t.issue
        .mockResolvedValueOnce({
          token: 'synthetic-read',
          expiresAt: t.at() + HOUR,
          useUntil: t.at() + HOUR,
          grantRevision: 1,
          missingRepositories: [],
        })
        .mockResolvedValueOnce({
          token: 'synthetic-write',
          expiresAt: t.at() + HOUR,
          useUntil: t.at() + HOUR,
          grantRevision: 2,
          missingRepositories: [],
        });
      t.readGrants.mockResolvedValue([grant('github', 2)]);
      await t.service.answer('github', null);
      t.advance(GRANT_CHECK_MS - 1);
      expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-read' });
      expect(t.readGrants).not.toHaveBeenCalled();
      t.advance(1);
      expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-write' });
      expect(t.readGrants).toHaveBeenCalledWith(ENDPOINT);
      expect(t.issue).toHaveBeenCalledTimes(2);
    });

    it('keeps a token whose grant stands, and reads the grants once for asks at the same time', async () => {
      const t = tokens([]);
      t.issue.mockResolvedValueOnce({
        token: 'synthetic-one',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: 3,
        missingRepositories: [],
      });
      t.readGrants.mockResolvedValue([grant('github', 3)]);
      await t.service.answer('github', null);
      t.advance(GRANT_CHECK_MS);
      const answers = await Promise.all([
        t.service.answer('github', null),
        t.service.answer('github', null),
      ]);
      expect(answers).toEqual([
        expect.objectContaining({ token: 'synthetic-one' }),
        expect.objectContaining({ token: 'synthetic-one' }),
      ]);
      expect(t.readGrants).toHaveBeenCalledTimes(1);
      expect(t.issue).toHaveBeenCalledTimes(1);
    });

    it("passes on Switch's refusal once the grant is gone", async () => {
      const t = tokens([]);
      t.issue
        .mockResolvedValueOnce({
          token: 'synthetic-one',
          expiresAt: t.at() + HOUR,
          useUntil: t.at() + HOUR,
          grantRevision: 1,
          missingRepositories: [],
        })
        .mockResolvedValueOnce({
          code: 'grant_missing',
          message: 'No GitHub grant.',
          retryable: false,
        });
      t.readGrants.mockResolvedValue([]);
      await t.service.answer('github', null);
      t.advance(GRANT_CHECK_MS);
      expect(await t.service.answer('github', null)).toMatchObject({
        kind: 'refused',
        code: 'grant_missing',
        final: true,
      });
    });

    it('keeps the token, with a warning, while the grants cannot be read', async () => {
      const t = tokens([]);
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      t.issue.mockResolvedValueOnce({
        token: 'synthetic-one',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: 1,
        missingRepositories: [],
      });
      t.readGrants.mockRejectedValue(new Error('offline'));
      await t.service.answer('github', null);
      t.advance(GRANT_CHECK_MS);
      expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-one' });
      expect(warn.mock.calls[0]?.[0]).toContain('offline');
      expect(warn.mock.calls[0]?.[0]).toContain(
        "Switch could not confirm this agent's github grant"
      );
      expect(t.issue).toHaveBeenCalledTimes(1);
    });

    it('holds a pasted credential within the hour, and drops it once its grant moves', async () => {
      vi.useFakeTimers({ now: Date.parse('2026-11-02T12:00:00Z'), toFake: ['Date'] });
      try {
        let revision = 1;
        const pasted = '{"public":{"site":"eu.example.test"},"secret":{"pat":"synthetic-pat"}}';
        const fetchImpl = vi.fn(
          async () =>
            new Response(
              JSON.stringify({
                token: pasted,
                expires_at: null,
                expires_in: null,
                use_until: new Date(Date.now() + HOUR).toISOString(),
                resources: {},
                grant_revision: revision,
              }),
              { status: 200 }
            )
        ) as unknown as typeof fetch;
        const redactions = new Redactions();
        const service = new AgentServiceTokens({
          endpoint: ENDPOINT,
          redactions,
          now: () => Date.now(),
          issue: (endpoint, name) => issueServiceToken(endpoint, name, fetchImpl),
          readGrants: async () => [grant('example', revision)],
        });
        const later = (ms: number) => vi.setSystemTime(Date.now() + ms);

        expect(await service.answer('example', null)).toMatchObject({ token: pasted });
        expect(redactions.text('synthetic-pat')).toBe('[REDACTED]');
        later(HOUR - REFRESH_BEFORE_MS - 1000);
        await service.answer('example', null);
        expect(fetchImpl).toHaveBeenCalledTimes(1);
        later(2000);
        await service.answer('example', null);
        expect(fetchImpl).toHaveBeenCalledTimes(2);
        revision = 2;
        later(GRANT_CHECK_MS);
        await service.answer('example', null);
        expect(fetchImpl).toHaveBeenCalledTimes(3);
      } finally {
        vi.useRealTimers();
      }
    });

    it('never reads the grants for a token from a Switch that names no revision', async () => {
      const t = tokens([]);
      t.issue.mockResolvedValueOnce({
        token: 'synthetic-one',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
      });
      await t.service.answer('github', null);
      t.advance(10 * GRANT_CHECK_MS);
      expect(await t.service.answer('github', null)).toMatchObject({ token: 'synthetic-one' });
      expect(t.readGrants).not.toHaveBeenCalled();
    });
  });
});
