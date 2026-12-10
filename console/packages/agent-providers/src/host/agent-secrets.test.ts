import { mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { generateSealingKeyPair, type SealingKeyPair } from '../sealed-login';
import { openAgentSecret, type SecretScope, sealAgentSecret } from '../sealed-secret';
import {
  type AgentSecretsAnswer,
  deliverAgentSecrets,
  keepDeliveredAt,
  receiveSessionSecrets,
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
beforeEach(() => {
  keys = generateSealingKeyPair();
});
afterEach(() => vi.restoreAllMocks());

/** The opener the controller binds: its own controller and agent, never what Switch names. */
function opener(expected = { controllerId: 'controller-1', agentId: 'agent-1' }): SecretOpener {
  return ({ scope, sealed }) => openAgentSecret({ keys, expected, scope, sealed, now: NOW });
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
  redactions = new Redactions()
): Promise<AgentSecretsAnswer> {
  return deliverAgentSecrets({
    endpoint: ENDPOINT,
    sessionId: 'session-1',
    openSecret,
    redactions,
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

  function receive(answer: AgentSecretsAnswer | Error, now = NOW) {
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
    const dir = sessionSecretsDir('session-1');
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
