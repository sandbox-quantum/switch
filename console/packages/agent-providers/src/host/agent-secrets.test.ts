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
  keepDeliveredAt,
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
  sessionMaxSeconds: 3600,
};
const ENV: SecretScope = { ...BASE, delivery: 'env' };
const FILE: SecretScope = {
  ...BASE,
  secretId: 'secret-2',
  name: 'EXAMPLE_DB_PASSWORD',
  delivery: 'file',
};
const HIDDEN: SecretScope = {
  ...BASE,
  secretId: 'secret-3',
  name: 'EXAMPLE_MCP_KEY',
  delivery: 'hidden',
  url: 'https://mcp.example.com/mcp',
  headerName: 'Authorization',
  headerTemplate: 'Bearer {EXAMPLE_MCP_KEY}',
};

let keys: SealingKeyPair;
/** The delivered session's root, where when each grant was first delivered is kept. */
let sessionRoot: string;
beforeEach(async () => {
  keys = generateSealingKeyPair();
  sessionRoot = await mkdtemp(join(tmpdir(), 'agent-secrets-session-'));
});
afterEach(async () => {
  vi.restoreAllMocks();
  await rm(sessionRoot, { recursive: true, force: true });
});

/** The opener the controller binds: its own controller and agent, never what Switch names. */
function opener(expected = { controllerId: 'controller-1', agentId: 'agent-1' }): SecretOpener {
  return Object.assign(
    ({ scope, sealed }: Parameters<SecretOpener>[0]) =>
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
    sessionRoot,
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
      ...HIDDEN,
      secretId: 'secret-4',
      name: 'example_mcp_key',
      headerTemplate: 'Bearer {example_mcp_key}',
    };
    const { fetchImpl, deliveries } = core([
      grant('grant-upper', HIDDEN),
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
    expect(await deliver(core([]).fetchImpl, null)).toEqual({ secrets: [], notices: [] });
  });

  it.each<[string, () => ReturnType<typeof grant>, SecretOpener | null, RegExp]>([
    [
      'tampered with',
      () => ({ ...grant('grant-env', ENV), scope: { ...ENV, sessionMaxSeconds: 7200 } }),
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
    answer: AgentSecretsAnswer | Error,
    now = NOW,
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
        root: base,
        sessionId: 'session-1',
        ask: async (ask) => {
          expect(ask).toEqual({ type: 'agent-secrets' });
          if (answer instanceof Error) throw answer;
          return answer;
        },
        readGrants,
        redactions,
        notices,
        now,
      }),
    };
  }

  it('writes file secrets into a private folder and names it, keeping the others in memory', async () => {
    const { received, redactions } = receive({
      secrets: [
        { grantId: 'grant-env', scope: ENV, value: VALUE },
        { grantId: 'grant-file', scope: FILE, value: OTHER_VALUE },
        { grantId: 'grant-hidden', scope: HIDDEN, value: 'example-hidden-value' },
      ],
      notices: [],
    });
    const secrets = await received;
    const dir = sessionSecretsDir('controller-1', 'session-1');
    expect(secrets.filesDir).toBe(dir);
    expect(secrets.env).toEqual({ EXAMPLE_API_KEY: VALUE });
    expect(secrets.hidden.map((secret) => secret.grantId)).toEqual(['grant-hidden']);
    expect(secrets.context).toEqual([
      expect.stringContaining(`${dir} (also $SWITCH_SECRETS_DIR): EXAMPLE_DB_PASSWORD`),
    ]);
    expect(await readFile(join(dir, 'EXAMPLE_DB_PASSWORD'), 'utf8')).toBe(OTHER_VALUE);
    if (process.platform !== 'win32') {
      expect((await stat(dir)).mode & 0o777).toBe(0o700);
      expect((await stat(join(dir, 'EXAMPLE_DB_PASSWORD'))).mode & 0o777).toBe(0o600);
    }
    expect(redactions.text(`${VALUE} ${OTHER_VALUE} example-hidden-value`)).toBe(
      '[REDACTED] [REDACTED] [REDACTED]'
    );
  });

  it('uses neither of two secrets whose names differ only in case, naming both', async () => {
    const { received, shown } = receive({
      secrets: [
        { grantId: 'grant-upper', scope: HIDDEN, value: VALUE },
        {
          grantId: 'grant-lower',
          scope: { ...HIDDEN, name: 'example_mcp_key' },
          value: OTHER_VALUE,
        },
        { grantId: 'grant-env', scope: ENV, value: VALUE },
      ],
      notices: [],
    });
    const secrets = await received;
    expect(secrets.hidden).toEqual([]);
    expect(secrets.env).toEqual({ EXAMPLE_API_KEY: VALUE });
    expect(shown).toEqual([expect.stringMatching(/EXAMPLE_MCP_KEY and example_mcp_key/)]);
  });

  it('makes no folder and names none without file secrets', async () => {
    const secrets = await receive({
      secrets: [{ grantId: 'grant-env', scope: ENV, value: VALUE }],
      notices: [],
    }).received;
    expect(secrets.filesDir).toBeNull();
    expect(secrets.context).toEqual([]);
  });

  it('shows the watcher’s notices and tells the agent', async () => {
    const { received, shown } = receive({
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
      NOW,
      async () => []
    );
    expect((await received).context).toEqual([]);
    expect(shown).toEqual([]);
  });

  it('keeps when each secret was first delivered across a restart of its host', async () => {
    const answer = { secrets: [{ grantId: 'grant-env', scope: ENV, value: VALUE }], notices: [] };
    await receive(answer).received;
    await receive(answer, new Date('2026-06-01T13:00:00Z')).received;
    await keepDeliveredAt(base, ['grant-file'], new Date('2026-06-01T14:00:00Z'));
    expect(JSON.parse(await readFile(join(base, 'secrets.json'), 'utf8'))).toEqual({
      deliveredAt: {
        'grant-env': NOW.toISOString(),
        'grant-file': '2026-06-01T14:00:00.000Z',
      },
    });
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
    return { read, ended: leases.recheck({ live, read, now: () => now }) };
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
    expect(await leases.recheck({ live: () => false, read, now: () => at(1) })).toEqual(new Map());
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
    const gone = await leases.recheck({ live: () => false, read: again.read, now: () => at(3) });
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
    const racing = leases.recheck({ live, read: () => read(), now: () => at(1) });
    await deliver(core([grant('grant-env', ENV)]).fetchImpl, opener(), new Redactions(), leases);
    answerRead([]);
    expect(await racing).toEqual(new Map());
    const ended = await recheck(leases, [], at(2)).ended;
    expect([...ended.keys()]).toEqual(['session-1']);
  });

  it('keeps a session Switch cannot confirm for an hour after it last did, and no longer', async () => {
    const leases = await delivered([grant('grant-env', { ...ENV, sessionMaxSeconds: 86_400 })]);
    const unreachable = new Error('connect ECONNREFUSED');
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(await recheck(leases, unreachable, at(30)).ended).toEqual(new Map());
    // A check Switch answers moves the hour on; a failed one never does.
    expect(
      await recheck(leases, [grant('grant-env', { ...ENV, sessionMaxSeconds: 86_400 })], at(40))
        .ended
    ).toEqual(new Map());
    expect(await recheck(leases, unreachable, at(99)).ended).toEqual(new Map());
    const ended = await recheck(leases, unreachable, at(100)).ended;
    expect(ended.get('session-1')).toEqual([
      expect.stringMatching(/Switch could not be reached to confirm it for an hour/),
    ]);
  });

  it('ends a session at its secret’s session limit, and a restarted host is not given it again', async () => {
    const scope: SecretScope = { ...ENV, sessionMaxSeconds: 600 };
    const leases = await delivered([grant('grant-env', scope)]);
    expect(await recheck(leases, [grant('grant-env', scope)], at(9)).ended).toEqual(new Map());
    const ended = await recheck(leases, [grant('grant-env', scope)], at(10)).ended;
    expect(ended.get('session-1')).toEqual([
      expect.stringMatching(/EXAMPLE_API_KEY and its time in this session is up/),
    ]);

    const { fetchImpl, deliveries } = core([grant('grant-env', scope)]);
    const again = await deliver(fetchImpl, opener(), new Redactions(), leases, at(11));
    expect(again).toEqual({
      secrets: [],
      notices: [
        'The secret EXAMPLE_API_KEY was not delivered to this session: its time in this session is up.',
      ],
    });
    expect(deliveries).toEqual([]);
    expect(leases.size).toBe(0);
    expect(JSON.parse(await readFile(join(sessionRoot, 'secrets.json'), 'utf8'))).toEqual({
      deliveredAt: { 'grant-env': NOW.toISOString() },
    });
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
    const scope: SecretScope = { ...ENV, sessionMaxSeconds: 600 };
    const limited = await delivered([grant('grant-env', scope)]);
    const back = await recheck(limited, [grant('grant-env', scope)], at(10, -60)).ended;
    expect(back.get('session-1')).toEqual([
      expect.stringMatching(/its time in this session is up/),
    ]);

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
