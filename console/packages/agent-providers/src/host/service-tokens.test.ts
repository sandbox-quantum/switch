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
  INSUFFICIENT_WINDOW_MS,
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
      withheld: [],
    };
    const second = {
      token: 'synthetic-two',
      expiresAt: t.at() + 2 * HOUR,
      useUntil: t.at() + 2 * HOUR,
      grantRevision: null,
      missingRepositories: [],
      withheld: [],
    };
    t.issue.mockResolvedValueOnce(first).mockResolvedValueOnce(second);
    expect(await t.service.answer('github', null, null)).toMatchObject({ token: 'synthetic-one' });
    t.advance(HOUR - REFRESH_BEFORE_MS - 1);
    expect(await t.service.answer('github', null, null)).toMatchObject({ token: 'synthetic-one' });
    t.advance(2);
    expect(await t.service.answer('github', null, null)).toMatchObject({ token: 'synthetic-two' });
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
        withheld: [],
      })
      .mockResolvedValueOnce({
        token: 'synthetic-day-long',
        expiresAt: t.at() + 24 * HOUR,
        useUntil: t.at() + 2 * HOUR,
        grantRevision: null,
        missingRepositories: [],
        withheld: [],
      });
    await t.service.answer('example', null, null);
    t.advance(HOUR - REFRESH_BEFORE_MS - 1);
    await t.service.answer('example', null, null);
    expect(t.issue).toHaveBeenCalledTimes(1);
    t.advance(2);
    await t.service.answer('example', null, null);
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
        withheld: [],
      })
      .mockRejectedValue(new Error('Switch could not be reached for an example token: offline'));
    await t.service.answer('example', null, null);
    t.advance(HOUR - 30_000);
    expect(await t.service.answer('example', null, null)).toMatchObject({
      kind: 'refused',
      code: 'unreachable',
    });
  });

  it('asks Switch once for sessions asking at the same time', async () => {
    const t = tokens([]);
    let release!: (value: IssuedServiceToken) => void;
    t.issue.mockReturnValueOnce(new Promise((resolve) => (release = resolve)));
    const asks = [t.service.answer('github', null, null), t.service.answer('github', null, null)];
    release({
      token: 'synthetic-shared',
      expiresAt: t.at() + HOUR,
      useUntil: t.at() + HOUR,
      grantRevision: null,
      missingRepositories: [],
      withheld: [],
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
        withheld: [],
      })
      .mockResolvedValueOnce({
        token: 'synthetic-fresh',
        expiresAt: t.at() + HOUR,
        useUntil: t.at() + HOUR,
        grantRevision: null,
        missingRepositories: [],
        withheld: [],
      })
      .mockResolvedValueOnce({
        token: 'synthetic-later',
        expiresAt: t.at() + 2 * HOUR,
        useUntil: t.at() + 2 * HOUR,
        grantRevision: null,
        missingRepositories: [],
        withheld: [],
      });
    await t.service.answer('github', null, null);
    expect(await t.service.answer('github', 'synthetic-revoked', null)).toMatchObject({
      token: 'synthetic-fresh',
    });
    // A report about a token already replaced changes nothing.
    expect(await t.service.answer('github', 'synthetic-revoked', null)).toMatchObject({
      token: 'synthetic-fresh',
    });
    const again = await t.service.answer('github', 'synthetic-fresh', null);
    expect(again).toMatchObject({ kind: 'refused', code: 'token_rejected', final: false });
    expect(t.issue).toHaveBeenCalledTimes(2);
    t.advance(REJECTION_WINDOW_MS);
    expect(await t.service.answer('github', 'synthetic-fresh', null)).toMatchObject({
      token: 'synthetic-later',
    });
    expect(t.issue).toHaveBeenCalledTimes(3);
  });

  const NO_ISSUES = [{ permission: 'issues', given: null }];

  function issued(
    t: ReturnType<typeof tokens>,
    token: string,
    withheld: IssuedServiceToken['withheld'],
    grantRevision: number | null = null
  ): IssuedServiceToken {
    return {
      token,
      expiresAt: t.at() + HOUR,
      useUntil: t.at() + HOUR,
      grantRevision,
      missingRepositories: [],
      withheld,
    };
  }

  it('asks for another token made without a permission when the service says it cannot do something, at most every five minutes', async () => {
    const t = tokens([]);
    t.issue
      .mockResolvedValueOnce(issued(t, 'synthetic-before', NO_ISSUES))
      .mockResolvedValueOnce(issued(t, 'synthetic-same', NO_ISSUES))
      .mockResolvedValueOnce(issued(t, 'synthetic-accepted', []));
    await t.service.answer('github', null, null);
    // Switch made the new one without Issues too, so the one in use stays:
    // the helper hands out the same token and doesn't tell the agent to retry.
    expect(await t.service.answer('github', null, 'synthetic-before')).toMatchObject({
      token: 'synthetic-before',
    });
    expect(t.issue).toHaveBeenCalledTimes(2);
    expect(await t.service.answer('github', null, null)).toMatchObject({
      token: 'synthetic-before',
    });
    // Within five minutes the token stands, for all it can still do.
    expect(await t.service.answer('github', null, 'synthetic-before')).toMatchObject({
      token: 'synthetic-before',
    });
    expect(t.issue).toHaveBeenCalledTimes(2);
    t.advance(INSUFFICIENT_WINDOW_MS);
    expect(await t.service.answer('github', null, 'synthetic-before')).toMatchObject({
      token: 'synthetic-accepted',
    });
    expect(t.issue).toHaveBeenCalledTimes(3);
  });

  it('hands out the new token when it was made with more, or under another grant', async () => {
    const t = tokens([]);
    t.issue
      .mockResolvedValueOnce(issued(t, 'synthetic-none', NO_ISSUES))
      .mockResolvedValueOnce(issued(t, 'synthetic-read', [{ permission: 'issues', given: 'read' }]))
      .mockResolvedValueOnce(
        issued(t, 'synthetic-regranted', [{ permission: 'issues', given: 'read' }], 4)
      );
    await t.service.answer('github', null, null);
    expect(await t.service.answer('github', null, 'synthetic-none')).toMatchObject({
      token: 'synthetic-read',
    });
    t.advance(INSUFFICIENT_WINDOW_MS);
    expect(await t.service.answer('github', null, 'synthetic-read')).toMatchObject({
      token: 'synthetic-regranted',
    });
  });

  it('keeps the token that works when Switch cannot issue another', async () => {
    const t = tokens([]);
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    t.issue
      .mockResolvedValueOnce(issued(t, 'synthetic-working', NO_ISSUES))
      .mockRejectedValueOnce(new Error('Switch could not be reached for a github token: offline'));
    await t.service.answer('github', null, null);
    expect(await t.service.answer('github', null, 'synthetic-working')).toMatchObject({
      token: 'synthetic-working',
    });
    expect(warn.mock.calls[0]?.[0]).toContain('offline');
    expect(await t.service.answer('github', null, null)).toMatchObject({
      token: 'synthetic-working',
    });
    expect(t.issue).toHaveBeenCalledTimes(2);
  });

  it('drops the token when Switch says the grant is gone instead of issuing another', async () => {
    const t = tokens([]);
    t.issue
      .mockResolvedValueOnce(issued(t, 'synthetic-doomed', NO_ISSUES))
      .mockResolvedValueOnce({
        code: 'grant_missing',
        message: 'No GitHub grant.',
        retryable: false,
      })
      .mockResolvedValueOnce(issued(t, 'synthetic-regranted', []));
    await t.service.answer('github', null, null);
    expect(await t.service.answer('github', null, 'synthetic-doomed')).toEqual({
      kind: 'refused',
      code: 'grant_missing',
      message: 'No GitHub grant.',
      final: true,
    });
    expect(await t.service.answer('github', null, null)).toMatchObject({
      token: 'synthetic-regranted',
    });
  });

  it('keeps a token made with everything its grant asks for, which another would not improve', async () => {
    const t = tokens([]);
    t.issue.mockResolvedValueOnce(issued(t, 'synthetic-whole', []));
    await t.service.answer('github', null, null);
    expect(await t.service.answer('github', null, 'synthetic-whole')).toMatchObject({
      token: 'synthetic-whole',
    });
    expect(t.issue).toHaveBeenCalledTimes(1);
  });

  it('keeps its token when told about one it no longer hands out', async () => {
    const t = tokens([]);
    t.issue.mockResolvedValueOnce(issued(t, 'synthetic-current', NO_ISSUES));
    await t.service.answer('github', null, null);
    expect(await t.service.answer('github', null, 'synthetic-older')).toMatchObject({
      token: 'synthetic-current',
    });
    expect(t.issue).toHaveBeenCalledTimes(1);
  });

  it('does not restore a token rejected while reissue was in flight', async () => {
    const t = tokens([]);
    let release!: (value: IssuedServiceToken) => void;
    t.issue
      .mockResolvedValueOnce(issued(t, 'synthetic-revoked', NO_ISSUES))
      .mockReturnValueOnce(new Promise((resolve) => (release = resolve)));
    await t.service.answer('github', null, null);
    const reissueAsk = t.service.answer('github', null, 'synthetic-revoked');
    const rejectAsk = t.service.answer('github', 'synthetic-revoked', null);
    release(issued(t, 'synthetic-replacement', NO_ISSUES));
    expect(await Promise.all([reissueAsk, rejectAsk])).toEqual([
      expect.objectContaining({ token: 'synthetic-replacement' }),
      expect.objectContaining({ token: 'synthetic-replacement' }),
    ]);
    expect(await t.service.answer('github', null, null)).toMatchObject({
      token: 'synthetic-replacement',
    });
    expect(t.issue).toHaveBeenCalledTimes(2);
  });

  it('does not return a token rejected while reissue failed transiently', async () => {
    const t = tokens([]);
    let fail!: (reason: Error) => void;
    t.issue
      .mockResolvedValueOnce(issued(t, 'synthetic-revoked', NO_ISSUES))
      .mockReturnValueOnce(new Promise((_resolve, reject) => (fail = reject)));
    await t.service.answer('github', null, null);
    const reissueAsk = t.service.answer('github', null, 'synthetic-revoked');
    const rejectAsk = t.service.answer('github', 'synthetic-revoked', null);
    fail(new Error('Switch could not be reached for a github token: offline'));
    expect(await Promise.all([reissueAsk, rejectAsk])).toEqual([
      expect.objectContaining({ kind: 'refused', code: 'unreachable' }),
      expect.objectContaining({ kind: 'refused', code: 'unreachable' }),
    ]);
  });

  it('keeps the renewed token cached without prompting a retry when reissue runs near expiry with unchanged permissions', async () => {
    const t = tokens([]);
    t.issue.mockResolvedValueOnce(issued(t, 'synthetic-expiring', NO_ISSUES));
    await t.service.answer('github', null, null);
    t.advance(HOUR - REFRESH_BEFORE_MS);
    t.issue.mockResolvedValueOnce(issued(t, 'synthetic-renewed', NO_ISSUES));
    expect(await t.service.answer('github', null, 'synthetic-expiring')).toMatchObject({
      token: 'synthetic-expiring',
    });
    expect(await t.service.answer('github', null, null)).toMatchObject({
      token: 'synthetic-renewed',
    });
    expect(t.issue).toHaveBeenCalledTimes(2);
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
        withheld: [],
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
        withheld: [],
      });
    await t.service.answer('github', null, null);
    t.advance(HOUR - REFRESH_BEFORE_MS + 1);
    expect(await t.service.answer('github', null, null)).toEqual({
      kind: 'refused',
      code: 'grant_missing',
      message: 'No GitHub grant.',
      final: true,
    });
    expect(await t.service.answer('github', null, null)).toMatchObject({
      token: 'synthetic-regranted',
    });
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
        withheld: [],
      })
      .mockResolvedValueOnce({ code: 'internal', message: 'GitHub is down.', retryable: true })
      .mockRejectedValueOnce(new Error('Switch could not be reached for a github token: offline'));
    await t.service.answer('github', null, null);
    t.advance(HOUR - REFRESH_BEFORE_MS + 1);
    expect(await t.service.answer('github', null, null)).toMatchObject({ token: 'synthetic-one' });
    expect(warn.mock.calls[0]?.[0]).toContain('GitHub is down.');
    t.advance(REFRESH_BEFORE_MS - 30_000);
    expect(await t.service.answer('github', null, null)).toEqual({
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
          withheld: [],
        })
        .mockResolvedValueOnce({
          token: 'synthetic-write',
          expiresAt: t.at() + HOUR,
          useUntil: t.at() + HOUR,
          grantRevision: 2,
          missingRepositories: [],
          withheld: [],
        });
      t.readGrants.mockResolvedValue([grant('github', 2)]);
      await t.service.answer('github', null, null);
      t.advance(GRANT_CHECK_MS - 1);
      expect(await t.service.answer('github', null, null)).toMatchObject({
        token: 'synthetic-read',
      });
      expect(t.readGrants).not.toHaveBeenCalled();
      t.advance(1);
      expect(await t.service.answer('github', null, null)).toMatchObject({
        token: 'synthetic-write',
      });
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
        withheld: [],
      });
      t.readGrants.mockResolvedValue([grant('github', 3)]);
      await t.service.answer('github', null, null);
      t.advance(GRANT_CHECK_MS);
      const answers = await Promise.all([
        t.service.answer('github', null, null),
        t.service.answer('github', null, null),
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
          withheld: [],
        })
        .mockResolvedValueOnce({
          code: 'grant_missing',
          message: 'No GitHub grant.',
          retryable: false,
        });
      t.readGrants.mockResolvedValue([]);
      await t.service.answer('github', null, null);
      t.advance(GRANT_CHECK_MS);
      expect(await t.service.answer('github', null, null)).toMatchObject({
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
        withheld: [],
      });
      t.readGrants.mockRejectedValue(new Error('offline'));
      await t.service.answer('github', null, null);
      t.advance(GRANT_CHECK_MS);
      expect(await t.service.answer('github', null, null)).toMatchObject({
        token: 'synthetic-one',
      });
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

        expect(await service.answer('example', null, null)).toMatchObject({ token: pasted });
        expect(redactions.text('synthetic-pat')).toBe('[REDACTED]');
        later(HOUR - REFRESH_BEFORE_MS - 1000);
        await service.answer('example', null, null);
        expect(fetchImpl).toHaveBeenCalledTimes(1);
        later(2000);
        await service.answer('example', null, null);
        expect(fetchImpl).toHaveBeenCalledTimes(2);
        revision = 2;
        later(GRANT_CHECK_MS);
        await service.answer('example', null, null);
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
        withheld: [],
      });
      await t.service.answer('github', null, null);
      t.advance(10 * GRANT_CHECK_MS);
      expect(await t.service.answer('github', null, null)).toMatchObject({
        token: 'synthetic-one',
      });
      expect(t.readGrants).not.toHaveBeenCalled();
    });
  });
});
