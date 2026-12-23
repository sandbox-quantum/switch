import { mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { generateSealingKeyPair, type SealingKeyPair } from '../sealed-login';
import {
  openAgentSecret,
  type SecretInstant,
  type SecretScope,
  sealAgentSecret,
} from '../sealed-secret';
import {
  type AgentSecretsAnswer,
  deliverAgentSecrets,
  deliverLiveSecrets,
  type LeasedSecret,
  type LiveOffer,
  type LiveSecretRequest,
  receiveSessionSecrets,
  SecretLeases,
  type SecretOpener,
} from './agent-secrets';
import { SDK_SESSIONS_DIR_ENV } from './launch';
import { Redactions } from './redaction';
import { ServiceNotices } from './service-notices';
import { sessionSecretsDir } from './session-secret-files';

const VALUE = 'example-secret-value-1234';
const OTHER_VALUE = 'example-other-secret-5678';
const NOW = new Date('2026-06-01T12:00:00Z');
const ENDPOINT = {
  endpoint: 'https://switch.example.test/api',
  token: 'agent-key',
  agentId: 'agent-1',
};
const BASE = {
  controllerId: 'controller-1',
  agentId: 'agent-1',
  secretId: 'secret-1',
  name: 'EXAMPLE_API_KEY',
  expiresAt: null,
};
const ENV: SecretScope = { ...BASE, delivery: 'env' };
const FILE: SecretScope = {
  ...BASE,
  secretId: 'secret-2',
  name: 'EXAMPLE_DB_PASSWORD',
  delivery: 'file',
};
const UPPER: SecretScope = {
  ...BASE,
  secretId: 'secret-3',
  name: 'EXAMPLE_MCP_KEY',
  delivery: 'env',
};

let keys: SealingKeyPair;
beforeEach(() => {
  keys = generateSealingKeyPair();
});
afterEach(() => {
  vi.restoreAllMocks();
});

/** The opener the controller binds: its own controller and agent, never what Switch names. */
function opener(expected = { controllerId: 'controller-1', agentId: 'agent-1' }): SecretOpener {
  return Object.assign(
    async ({ scope, sealed }: Parameters<SecretOpener>[0]) =>
      openAgentSecret({ keys, expected, scope, sealed, now: NOW }),
    { controllerId: expected.controllerId }
  );
}

function grant(id: string, scope: SecretScope, value = VALUE, revision = 1) {
  return {
    grant_id: id,
    revision,
    delivery: scope.delivery,
    scope,
    sealed: sealAgentSecret({ publicKey: keys.publicKey, scope, value }),
  };
}

/** Switch, answering the grants route with `grants` and the deliveries route with `delivered`. */
function core(
  grants: unknown[] | Error,
  delivered: (body: unknown) => Response = () => Response.json({ recorded: 1 })
) {
  const deliveries: unknown[] = [];
  const fetchImpl = vi.fn<typeof fetch>(async (url, init) => {
    if (String(url).endsWith('/agents/agent-1/secret-grants')) {
      if (grants instanceof Error) throw grants;
      return Response.json({ grants });
    }
    expect(String(url)).toBe('https://switch.example.test/api/agents/agent-1/secret-deliveries');
    const body = JSON.parse(String(init?.body));
    deliveries.push(body);
    return delivered(body);
  });
  return { fetchImpl, deliveries };
}

async function deliver(
  fetchImpl: typeof fetch,
  openSecret: SecretOpener | null = opener(),
  redactions = new Redactions(),
  leases = new SecretLeases(),
  now: SecretInstant = { wall: NOW, mono: 0 }
): Promise<AgentSecretsAnswer> {
  return deliverAgentSecrets({
    endpoint: ENDPOINT,
    sessionId: 'session-1',
    openSecret,
    redactions,
    leases,
    now: () => now,
    fetch: fetchImpl,
  });
}

describe('delivering an agent’s secrets at launch', () => {
  it('opens every grant, records the revisions delivered, and only then answers', async () => {
    const redactions = new Redactions();
    const { fetchImpl, deliveries } = core(
      [grant('grant-env', ENV, VALUE, 3), grant('grant-file', FILE, OTHER_VALUE, 7)],
      () => {
        // Scrubbed before the delivery is recorded, let alone answered.
        expect(redactions.text(`${VALUE} ${OTHER_VALUE}`)).toBe('[REDACTED] [REDACTED]');
        return Response.json({ recorded: 2 });
      }
    );
    const answer = await deliver(fetchImpl, opener(), redactions);
    expect(deliveries).toEqual([
      {
        session_id: 'session-1',
        deliveries: [
          { grant_id: 'grant-env', revision: 3 },
          { grant_id: 'grant-file', revision: 7 },
        ],
      },
    ]);
    expect(answer).toEqual({
      controllerId: 'controller-1',
      secrets: [
        { grantId: 'grant-env', scope: ENV, value: VALUE },
        { grantId: 'grant-file', scope: FILE, value: OTHER_VALUE },
      ],
      notices: [],
    });
  });

  it('starts without its secrets, and says so, when Switch cannot be reached', async () => {
    const answer = await deliver(core(new Error('connect ECONNREFUSED')).fetchImpl);
    expect(answer.secrets).toEqual([]);
    expect(answer.notices).toEqual([
      expect.stringMatching(
        /^This session started without its agent's secrets: Switch could not be reached .*ECONNREFUSED/
      ),
    ]);
  });

  it('starts without its secrets when the delivery cannot be recorded', async () => {
    const { fetchImpl, deliveries } = core([grant('grant-env', ENV)], () =>
      Response.json({ error: 'nope' }, { status: 409 })
    );
    const answer = await deliver(fetchImpl);
    expect(deliveries).toHaveLength(1);
    expect(answer.secrets).toEqual([]);
    expect(answer.notices).toEqual([expect.stringContaining('HTTP 409')]);
    expect(JSON.stringify(answer)).not.toContain(VALUE);
  });

  it('says a machine that cannot open secrets has some it was not given, naming them', async () => {
    const { fetchImpl, deliveries } = core([grant('grant-env', ENV)]);
    const answer = await deliver(fetchImpl, null);
    expect(answer.secrets).toEqual([]);
    expect(answer.notices).toEqual([
      expect.stringMatching(/EXAMPLE_API_KEY.*cannot be opened yet/),
    ]);
    expect(deliveries).toEqual([]);
  });

  it('delivers neither of two secrets whose names differ only in case, naming both', async () => {
    const lower: SecretScope = {
      ...UPPER,
      secretId: 'secret-4',
      name: 'example_mcp_key',
    };
    const { fetchImpl, deliveries } = core([
      grant('grant-upper', UPPER),
      grant('grant-lower', lower, OTHER_VALUE),
      grant('grant-env', ENV),
    ]);
    const leases = new SecretLeases();
    const answer = await deliver(fetchImpl, opener(), new Redactions(), leases);
    expect(answer.secrets.map((secret) => secret.grantId)).toEqual(['grant-env']);
    expect(answer.notices).toEqual([
      'The secrets EXAMPLE_MCP_KEY and example_mcp_key were not delivered to this session: their names differ only in case. Rename one of them in Switch Console.',
    ]);
    expect(deliveries).toEqual([
      { session_id: 'session-1', deliveries: [{ grant_id: 'grant-env', revision: 1 }] },
    ]);
  });

  it('says nothing on a machine that cannot open secrets when the agent has none', async () => {
    expect(await deliver(core([]).fetchImpl, null)).toEqual({
      controllerId: null,
      secrets: [],
      notices: [],
    });
  });

  it.each<[string, () => ReturnType<typeof grant>, SecretOpener | null, RegExp]>([
    [
      'tampered with',
      () => ({ ...grant('grant-env', ENV), scope: { ...ENV, expiresAt: '2030-01-01T00:00:00Z' } }),
      null,
      /does not open for this scope/,
    ],
    [
      'expired',
      () => grant('grant-env', { ...ENV, expiresAt: '2026-05-01T00:00:00Z' }),
      null,
      /expired at 2026-05-01/,
    ],
    [
      'for another agent',
      () => grant('grant-env', { ...ENV, agentId: 'agent-2' }),
      null,
      /another agent \(agent-2\)/,
    ],
    [
      "for another machine, as this one's controller runs it",
      () => grant('grant-env', ENV),
      opener({ controllerId: 'controller-2', agentId: 'agent-1' }),
      /another machine \(controller-1\)/,
    ],
  ])('skips a grant %s, naming it and why, and delivers the rest', async (_, bad, open, why) => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { fetchImpl, deliveries } = core([bad(), grant('grant-file', FILE, OTHER_VALUE)]);
    const answer = await deliver(fetchImpl, open ?? opener());
    expect(answer.notices[0]).toMatch(
      new RegExp(`^The secret EXAMPLE_API_KEY was not delivered to this session: .*${why.source}`)
    );
    if (open) {
      expect(answer.secrets).toEqual([]);
      expect(answer.notices).toHaveLength(2);
    } else {
      expect(answer.notices).toHaveLength(1);
      expect(answer.secrets.map((secret) => secret.grantId)).toEqual(['grant-file']);
      expect(deliveries).toEqual([
        { session_id: 'session-1', deliveries: [{ grant_id: 'grant-file', revision: 1 }] },
      ]);
    }
    expect(JSON.stringify(answer.notices)).not.toContain(VALUE);
    expect(JSON.stringify(warn.mock.calls)).not.toContain(VALUE);
  });

  it('waits for an opener that answers later, as one over the hub does, before recording', async () => {
    const redactions = new Redactions();
    const inner = opener();
    const slow: SecretOpener = Object.assign(
      async (grant: Parameters<SecretOpener>[0]) => {
        await new Promise((resolve) => setTimeout(resolve, 20));
        return inner(grant);
      },
      { controllerId: inner.controllerId }
    );
    const { fetchImpl, deliveries } = core([grant('grant-env', ENV)], () => {
      expect(redactions.text(VALUE)).toBe('[REDACTED]');
      return Response.json({ recorded: 1 });
    });
    const answer = await deliver(fetchImpl, slow, redactions);
    expect(answer.secrets).toEqual([{ grantId: 'grant-env', scope: ENV, value: VALUE }]);
    expect(deliveries).toHaveLength(1);
  });

  it('leaves out a secret its opener rejects, saying why, and delivers the rest', async () => {
    const inner = opener();
    const refusing: SecretOpener = Object.assign(
      async (grant: Parameters<SecretOpener>[0]) => {
        if (grant.scope.name === ENV.name)
          throw new Error('the agent controller hub closed before it opened it');
        return inner(grant);
      },
      { controllerId: inner.controllerId }
    );
    const { fetchImpl, deliveries } = core([
      grant('grant-env', ENV),
      grant('grant-file', FILE, OTHER_VALUE),
    ]);
    const answer = await deliver(fetchImpl, refusing);
    expect(answer.notices).toEqual([
      'The secret EXAMPLE_API_KEY was not delivered to this session: the agent controller hub closed before it opened it.',
    ]);
    expect(answer.secrets.map((secret) => secret.grantId)).toEqual(['grant-file']);
    expect(deliveries).toEqual([
      { session_id: 'session-1', deliveries: [{ grant_id: 'grant-file', revision: 1 }] },
    ]);
  });
});

describe('a session host receiving its secrets', () => {
  let base: string;
  beforeEach(async () => {
    base = await mkdtemp(join(tmpdir(), 'agent-secrets-'));
    process.env[SDK_SESSIONS_DIR_ENV] = join(base, 'sdk-sessions');
  });
  afterEach(async () => {
    delete process.env[SDK_SESSIONS_DIR_ENV];
    await rm(base, { recursive: true, force: true });
  });

  function receive(
    answer: (Omit<AgentSecretsAnswer, 'controllerId'> & { controllerId?: string | null }) | Error,
    readGrants: () => Promise<unknown[]> = async () => {
      throw new Error('Switch could not be reached.');
    }
  ) {
    const redactions = new Redactions();
    const notices = new ServiceNotices();
    const shown: string[] = [];
    notices.attach(async (message) => void shown.push(message));
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    return {
      redactions,
      shown,
      received: receiveSessionSecrets({
        sessionId: 'session-1',
        ask: async (ask) => {
          expect(ask).toEqual({ type: 'agent-secrets' });
          if (answer instanceof Error) throw answer;
          return { controllerId: 'controller-1', ...answer };
        },
        readGrants,
        redactions,
        notices,
      }),
    };
  }

  it('writes file secrets into a private folder and names it, keeping the others in memory', async () => {
    const { received, redactions } = receive({
      secrets: [
        { grantId: 'grant-env', scope: ENV, value: VALUE },
        { grantId: 'grant-file', scope: FILE, value: OTHER_VALUE },
      ],
      notices: [],
    });
    const secrets = await received;
    const dir = sessionSecretsDir('controller-1', 'session-1');
    expect(secrets.filesDir).toBe(dir);
    expect(secrets.env).toEqual({ EXAMPLE_API_KEY: VALUE });
    expect(secrets.context).toEqual([
      expect.stringContaining(`${dir} (also $SWITCH_SECRETS_DIR): EXAMPLE_DB_PASSWORD`),
    ]);
    expect(await readFile(join(dir, 'EXAMPLE_DB_PASSWORD'), 'utf8')).toBe(OTHER_VALUE);
    if (process.platform !== 'win32') {
      expect((await stat(dir)).mode & 0o777).toBe(0o700);
      expect((await stat(join(dir, 'EXAMPLE_DB_PASSWORD'))).mode & 0o777).toBe(0o600);
    }
    expect(redactions.text(`${VALUE} ${OTHER_VALUE}`)).toBe('[REDACTED] [REDACTED]');
  });

  it('uses neither of two secrets whose names differ only in case, naming both', async () => {
    const { received, shown } = receive({
      secrets: [
        { grantId: 'grant-upper', scope: UPPER, value: VALUE },
        {
          grantId: 'grant-lower',
          scope: { ...UPPER, name: 'example_mcp_key' },
          value: OTHER_VALUE,
        },
        { grantId: 'grant-env', scope: ENV, value: VALUE },
      ],
      notices: [],
    });
    const secrets = await received;
    expect(secrets.env).toEqual({ EXAMPLE_API_KEY: VALUE });
    expect(shown).toEqual([expect.stringMatching(/EXAMPLE_MCP_KEY and example_mcp_key/)]);
  });

  it('makes an empty folder without file secrets, and names it, for one given while it runs', async () => {
    const secrets = await receive({
      secrets: [{ grantId: 'grant-env', scope: ENV, value: VALUE }],
      notices: [],
    }).received;
    const dir = sessionSecretsDir('controller-1', 'session-1');
    expect(secrets.filesDir).toBe(dir);
    if (process.platform !== 'win32') expect((await stat(dir)).mode & 0o777).toBe(0o700);
    expect(secrets.context).toEqual([
      expect.stringContaining(
        `${dir} (also $SWITCH_SECRETS_DIR). One your owner gives you while this session runs appears there too`
      ),
    ]);
  });

  it('makes no folder where its watcher cannot open secrets', async () => {
    const secrets = await receive({ controllerId: null, secrets: [], notices: [] }).received;
    expect(secrets.filesDir).toBeNull();
    expect(secrets.context).toEqual([]);
  });

  it('shows the watcher’s notices and tells the agent', async () => {
    const { received, shown } = receive({
      controllerId: null,
      secrets: [],
      notices: ['The secret X was not delivered.'],
    });
    expect((await received).context).toEqual(['The secret X was not delivered.']);
    expect(shown).toEqual(['The secret X was not delivered.']);
  });

  it('starts without its secrets, and says so, when its parent does not answer', async () => {
    const { received, shown } = receive(
      new Error('The parent process went away before it answered.')
    );
    const secrets = await received;
    expect(secrets.env).toEqual({});
    expect(shown).toEqual([
      expect.stringMatching(
        /^This session started without its agent's secrets: The parent process went away/
      ),
    ]);
  });

  it('says nothing when its parent does not answer and Switch lists no secrets for the agent', async () => {
    const { received, shown } = receive(
      new Error('No room watcher is running for agent agent-1 here.'),
      async () => []
    );
    expect((await received).context).toEqual([]);
    expect(shown).toEqual([]);
  });
});

describe('rechecking the secrets running sessions hold', () => {
  /** `minutes` after the delivery at NOW on the monotonic clock, with the wall clock moved by `shift` minutes. */
  const at = (minutes: number, shift = 0): SecretInstant => ({
    wall: new Date(NOW.getTime() + (minutes + shift) * 60_000),
    mono: minutes * 60_000,
  });
  const live = () => true;

  /** Delivers `grants` into session-1 at NOW and returns the leases holding them. */
  async function delivered(grants: ReturnType<typeof grant>[]): Promise<SecretLeases> {
    const leases = new SecretLeases();
    const answer = await deliver(core(grants).fetchImpl, opener(), new Redactions(), leases);
    expect(answer.secrets).toHaveLength(grants.length);
    return leases;
  }

  function recheck(leases: SecretLeases, grants: unknown[] | Error, now: SecretInstant) {
    const read = vi.fn(async () => {
      if (grants instanceof Error) throw grants;
      return grants as ReturnType<typeof grant>[];
    });
    return { read, ended: leases.recheck({ live, read, now: () => now, deliver: async () => [] }) };
  }

  it('reads nothing when no running session holds a secret', async () => {
    const leases = new SecretLeases();
    const { read, ended } = recheck(leases, [], at(1));
    expect(await ended).toEqual(new Map());
    expect(read).not.toHaveBeenCalled();
  });

  it('forgets a session whose host is gone, and then reads nothing', async () => {
    const leases = await delivered([grant('grant-env', ENV)]);
    const read = vi.fn(async () => []);
    expect(
      await leases.recheck({ live: () => false, read, now: () => at(1), deliver: async () => [] })
    ).toEqual(new Map());
    expect(read).not.toHaveBeenCalled();
    expect(leases.size).toBe(0);
  });

  it('keeps a session whose grants are unchanged', async () => {
    const leases = await delivered([grant('grant-env', ENV)]);
    expect(await recheck(leases, [grant('grant-env', ENV)], at(1)).ended).toEqual(new Map());
    expect(leases.size).toBe(1);
  });

  it.each([
    ['revoked', () => [], /EXAMPLE_API_KEY and its owner revoked it/],
    [
      'changed',
      () => [grant('grant-env', ENV, VALUE, 2)],
      /EXAMPLE_API_KEY and its owner changed it/,
    ],
  ])('ends a session whose grant was %s', async (_, now, why) => {
    const leases = await delivered([grant('grant-env', ENV), grant('grant-file', FILE)]);
    const ended = await recheck(leases, [...now(), grant('grant-file', FILE)], at(1)).ended;
    expect([...ended]).toEqual([['session-1', [expect.stringMatching(why)]]]);
    // Until its host is gone it is named again, to be stopped again, with nothing read or told.
    const again = recheck(leases, new Error('not read'), at(2));
    expect([...(await again.ended)]).toEqual([['session-1', []]]);
    expect(again.read).not.toHaveBeenCalled();
    const gone = await leases.recheck({
      live: () => false,
      read: again.read,
      now: () => at(3),
      deliver: async () => [],
    });
    expect(gone).toEqual(new Map());
    expect(leases.size).toBe(0);
  });

  it('ends a session whose grant was revoked during its launch, at the first check after it', async () => {
    const leases = new SecretLeases();
    let answerRead: (grants: unknown[]) => void = () => {};
    const read = vi.fn(
      () => new Promise<ReturnType<typeof grant>[]>((resolve) => (answerRead = resolve as never))
    );
    // A check already reading when the session is delivered to holds it on to the next.
    const racing = leases.recheck({
      live,
      read: () => read(),
      now: () => at(1),
      deliver: async () => [],
    });
    await deliver(core([grant('grant-env', ENV)]).fetchImpl, opener(), new Redactions(), leases);
    answerRead([]);
    expect(await racing).toEqual(new Map());
    const ended = await recheck(leases, [], at(2)).ended;
    expect([...ended.keys()]).toEqual(['session-1']);
  });

  it('keeps a session Switch cannot confirm for an hour after it last did, and no longer', async () => {
    const leases = await delivered([grant('grant-env', ENV)]);
    const unreachable = new Error('connect ECONNREFUSED');
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(await recheck(leases, unreachable, at(30)).ended).toEqual(new Map());
    // A check Switch answers moves the hour on; a failed one never does.
    expect(await recheck(leases, [grant('grant-env', ENV)], at(40)).ended).toEqual(new Map());
    expect(await recheck(leases, unreachable, at(99)).ended).toEqual(new Map());
    const ended = await recheck(leases, unreachable, at(100)).ended;
    expect(ended.get('session-1')).toEqual([
      expect.stringMatching(/Switch could not be reached to confirm it for an hour/),
    ]);
  });

  it('ends a session when its secret’s stored expiry passes', async () => {
    const expiry = at(5).wall.toISOString();
    const scope: SecretScope = { ...ENV, expiresAt: expiry };
    const leases = await delivered([grant('grant-env', scope)]);
    const ended = await recheck(leases, [grant('grant-env', scope)], at(5)).ended;
    expect(ended.get('session-1')).toEqual([
      expect.stringMatching(new RegExp(`it expired at ${expiry}`)),
    ]);
  });

  it('is not kept longer by setting the clock back, and still ends at the expiry when it is set forward', async () => {
    const scope: SecretScope = { ...ENV, expiresAt: at(10).wall.toISOString() };
    const limited = await delivered([grant('grant-env', scope)]);
    const back = await recheck(limited, [grant('grant-env', scope)], at(10, -60)).ended;
    expect(back.get('session-1')).toEqual([expect.stringMatching(/it expired at/)]);

    const offline = await delivered([grant('grant-env', ENV)]);
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const unreachable = await recheck(offline, new Error('connect ECONNREFUSED'), at(60, -60))
      .ended;
    expect(unreachable.get('session-1')).toEqual([
      expect.stringMatching(/Switch could not be reached to confirm it for an hour/),
    ]);

    const expiring: SecretScope = { ...ENV, expiresAt: at(30).wall.toISOString() };
    const forward = await delivered([grant('grant-env', expiring)]);
    const ended = await recheck(forward, [grant('grant-env', expiring)], at(5, 30)).ended;
    expect(ended.get('session-1')).toEqual([expect.stringMatching(/it expired at/)]);
  });
});

describe('delivering a secret given while a session runs', () => {
  const live = () => true;
  const at = (minutes: number): SecretInstant => ({
    wall: new Date(NOW.getTime() + minutes * 60_000),
    mono: minutes * 60_000,
  });

  /** A delivery that holds every grant it is offered, recording the offers. */
  function offers() {
    const made: LiveOffer[] = [];
    const deliver = vi.fn(async (offer: LiveOffer): Promise<LeasedSecret[]> => {
      made.push(offer);
      return offer.added.map((grant) => ({
        grantId: grant.grant_id,
        revision: grant.revision,
        scope: grant.scope as SecretScope,
        lease: { heldSince: offer.readAt, lastConfirmedMono: offer.readAt.mono },
      }));
    });
    return { made, deliver };
  }

  it('offers a running session, once, a grant added since it started, and ends it when that is revoked', async () => {
    const leases = new SecretLeases();
    await deliver(core([grant('grant-env', ENV)]).fetchImpl, opener(), new Redactions(), leases);
    const { made, deliver: offer } = offers();
    const now = [grant('grant-env', ENV), grant('grant-file', FILE, OTHER_VALUE)];
    const read = async () => now;
    expect(await leases.recheck({ live, read, now: () => at(1), deliver: offer })).toEqual(
      new Map()
    );
    expect(made.map((o) => [o.sessionId, o.added.map((g) => g.grant_id)])).toEqual([
      ['session-1', ['grant-file']],
    ]);
    await leases.recheck({ live, read, now: () => at(2), deliver: offer });
    expect(offer).toHaveBeenCalledTimes(1);
    const ended = await leases.recheck({
      live,
      read: async () => [grant('grant-env', ENV)],
      now: () => at(3),
      deliver: offer,
    });
    expect(ended.get('session-1')).toEqual([
      expect.stringMatching(/EXAMPLE_DB_PASSWORD and its owner revoked it/),
    ]);
  });

  it('holds a session started with no secrets, and offers it the first one given', async () => {
    const leases = new SecretLeases();
    await deliver(core([]).fetchImpl, opener(), new Redactions(), leases);
    expect(leases.size).toBe(1);
    const { made, deliver: offer } = offers();
    await leases.recheck({
      live,
      read: async () => [grant('grant-file', FILE)],
      now: () => at(1),
      deliver: offer,
    });
    expect(made[0]!.added.map((g) => g.grant_id)).toEqual(['grant-file']);
  });

  it('holds nothing on a machine that cannot open secrets', async () => {
    const leases = new SecretLeases();
    await deliver(core([]).fetchImpl, null, new Redactions(), leases);
    expect(leases.size).toBe(0);
  });

  it('offers a grant again at the next check when its delivery failed', async () => {
    const leases = new SecretLeases();
    await deliver(core([]).fetchImpl, opener(), new Redactions(), leases);
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const failing = vi.fn(async (): Promise<LeasedSecret[]> => {
      throw new Error('Switch refused the delivery of this agent’s secrets (HTTP 503).');
    });
    const read = async () => [grant('grant-file', FILE)];
    await leases.recheck({ live, read, now: () => at(1), deliver: failing });
    await leases.recheck({ live, read, now: () => at(2), deliver: failing });
    expect(failing).toHaveBeenCalledTimes(2);
  });

  it('hands a host that took over during the delivery nothing, and offers it the grant itself', async () => {
    const leases = new SecretLeases();
    await deliver(core([]).fetchImpl, opener(), new Redactions(), leases);
    const added = grant('grant-file', FILE, OTHER_VALUE);
    let record!: () => void;
    const recording = new Promise<void>((resolve) => (record = resolve));
    const { fetchImpl } = core([], () => Response.json({ recorded: 1 }));
    const paused = vi.fn<typeof fetch>(async (...args) => {
      await recording;
      return fetchImpl(...args);
    });
    const sent: LiveSecretRequest[] = [];
    const offered: string[][] = [];
    const deliverLive = (offer: LiveOffer) => {
      offered.push(offer.added.map((g) => g.grant_id));
      return deliverLiveSecrets(offer, {
        endpoint: ENDPOINT,
        openSecret: opener(),
        redact: () => {},
        send: async (request) => void sent.push(request),
        fetch: paused,
      });
    };
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const read = async () => [added];
    const first = leases.recheck({ live, read, now: () => at(1), deliver: deliverLive });
    await vi.waitFor(() => expect(paused).toHaveBeenCalled());
    // The host restarts while the delivery is being recorded; its own launch held nothing.
    leases.forget('session-1');
    leases.hold('session-1', [], []);
    record();
    expect(await first).toEqual(new Map());
    expect(sent).toEqual([]);
    expect(warn).toHaveBeenCalledWith(expect.stringMatching(/its host changed/));
    // The new host is offered the grant at the next check, and then holds it: revoking it ends the session.
    await leases.recheck({ live, read, now: () => at(2), deliver: deliverLive });
    expect(offered).toEqual([['grant-file'], ['grant-file']]);
    expect(sent).toEqual([
      { type: 'agent-secret', secret: { grantId: 'grant-file', scope: FILE, value: OTHER_VALUE } },
    ]);
    const ended = await leases.recheck({
      live,
      read: async () => [],
      now: () => at(3),
      deliver: deliverLive,
    });
    expect(ended.get('session-1')).toEqual([
      expect.stringMatching(/EXAMPLE_DB_PASSWORD and its owner revoked it/),
    ]);
  });

  function liveDelivery(
    added: ReturnType<typeof grant>[],
    grants: ReturnType<typeof grant>[],
    fetchImpl: typeof fetch,
    openSecret = opener(),
    redactions = new Redactions(),
    sent: LiveSecretRequest[] = []
  ) {
    const delivered = deliverLiveSecrets(
      {
        sessionId: 'session-1',
        added,
        grants,
        readAt: { wall: NOW, mono: 0 },
        current: () => true,
      },
      {
        endpoint: ENDPOINT,
        openSecret,
        redact: (value) => redactions.add(value),
        send: async (request) => {
          // Scrubbed before the host is handed it.
          if (request.type === 'agent-secret')
            expect(redactions.text(request.secret.value)).toBe('[REDACTED]');
          sent.push(request);
        },
        fetch: fetchImpl,
      }
    );
    return { redactions, sent, delivered };
  }

  it('redacts a grant added mid-session, records its delivery, and only then hands it to the host', async () => {
    const added = grant('grant-file', FILE, OTHER_VALUE, 4);
    const redactions = new Redactions();
    const sent: LiveSecretRequest[] = [];
    let sentBeforeRecord = false;
    const { fetchImpl, deliveries } = core([], () => {
      sentBeforeRecord = sent.length > 0;
      expect(redactions.text(OTHER_VALUE)).toBe('[REDACTED]');
      return Response.json({ recorded: 1 });
    });
    const live = liveDelivery(
      [added],
      [grant('grant-env', ENV), added],
      fetchImpl,
      opener(),
      redactions,
      sent
    );
    const leased = await live.delivered;
    expect(sentBeforeRecord).toBe(false);
    expect(deliveries).toEqual([
      { session_id: 'session-1', deliveries: [{ grant_id: 'grant-file', revision: 4 }] },
    ]);
    expect(live.sent).toEqual([
      { type: 'agent-secret', secret: { grantId: 'grant-file', scope: FILE, value: OTHER_VALUE } },
    ]);
    expect(leased).toEqual([
      expect.objectContaining({ grantId: 'grant-file', revision: 4, scope: FILE }),
    ]);
  });

  it.each<[string, () => ReturnType<typeof grant>, SecretOpener, RegExp]>([
    [
      'expired',
      () => grant('grant-env', { ...ENV, expiresAt: '2026-05-01T00:00:00Z' }),
      opener(),
      /expired at 2026-05-01/,
    ],
    [
      'for another agent',
      () => grant('grant-env', { ...ENV, agentId: 'agent-2' }),
      opener(),
      /another agent \(agent-2\)/,
    ],
    [
      'for another machine',
      () => grant('grant-env', ENV),
      opener({ controllerId: 'controller-2', agentId: 'agent-1' }),
      /another machine \(controller-1\)/,
    ],
  ])('does not deliver a grant %s, and says why', async (_, bad, openSecret, why) => {
    const { fetchImpl, deliveries } = core([]);
    const added = bad();
    const live = liveDelivery([added], [added], fetchImpl, openSecret);
    expect(await live.delivered).toEqual([]);
    expect(deliveries).toEqual([]);
    expect(live.sent).toEqual([{ type: 'notice', message: expect.stringMatching(why) }]);
    expect(JSON.stringify(live.sent)).not.toContain(VALUE);
  });

  it('does not deliver one whose name differs only in case from another of the agent’s', async () => {
    const { fetchImpl, deliveries } = core([]);
    const added = grant('grant-lower', { ...UPPER, secretId: 'secret-4', name: 'example_mcp_key' });
    const live = liveDelivery([added], [grant('grant-upper', UPPER), added], fetchImpl);
    expect(await live.delivered).toEqual([]);
    expect(deliveries).toEqual([]);
    expect(live.sent).toEqual([
      {
        type: 'notice',
        message: expect.stringMatching(/example_mcp_key .*same name but for case/),
      },
    ]);
  });

  it('hands the host nothing when the delivery cannot be recorded', async () => {
    const { fetchImpl } = core([], () => Response.json({ error: 'nope' }, { status: 409 }));
    const live = liveDelivery([grant('grant-file', FILE)], [grant('grant-file', FILE)], fetchImpl);
    await expect(live.delivered).rejects.toThrow(/HTTP 409/);
    expect(live.sent).toEqual([]);
  });
});
