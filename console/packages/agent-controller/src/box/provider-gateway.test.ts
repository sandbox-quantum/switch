import {
  createServer,
  type IncomingHttpHeaders,
  request,
  type Server,
  type ServerResponse,
} from 'node:http';
import type { AddressInfo } from 'node:net';
import { setTimeout as delay } from 'node:timers/promises';
import { gzipSync } from 'node:zlib';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { Logger } from '../log';
import { ChatgptRefreshRefused, ChatgptRefreshUnreachable } from './chatgpt-tokens';
import {
  baseUrlWithToken,
  GATEWAY_TOKEN_PREFIX,
  PROBE_LIFETIME_MS,
  PROBE_MAX_CALLS,
  type GatewayDeps,
  type GatewayProvider,
  type GatewayRoute,
  ProviderGateway,
  upstreamFor,
} from './provider-gateway';
import { standInSend } from './stand-in-upstream';
import { TokenRefused, TokenUnreachable } from './vertex-tokens';

/** A stand-in provider: records what reached it and answers as each test says. */
class Upstream {
  server: Server | null = null;
  url = '';
  seen: { method: string; path: string; headers: IncomingHttpHeaders; body: string }[] = [];
  respond: (res: ServerResponse) => void | Promise<void> = (res) => {
    res.writeHead(200, { 'content-type': 'application/json', 'set-cookie': 'upstream=1' });
    res.end('{"ok":true}');
  };

  async start(): Promise<void> {
    this.server = createServer((req, res) => {
      const chunks: Buffer[] = [];
      req.on('data', (chunk: Buffer) => chunks.push(chunk));
      req.on('end', () => {
        this.seen.push({
          method: req.method ?? '',
          path: req.url ?? '',
          headers: req.headers,
          body: Buffer.concat(chunks).toString('utf8'),
        });
        void this.respond(res);
      });
    });
    await new Promise<void>((resolve) => this.server!.listen(0, '127.0.0.1', resolve));
    this.url = `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
  }

  async stop(): Promise<void> {
    this.server?.closeAllConnections();
    await new Promise<void>((resolve) => this.server?.close(() => resolve()));
  }
}

type Call = {
  status: number;
  headers: IncomingHttpHeaders;
  body: string;
  bytes: Buffer;
  firstChunkAt: number;
};

function call(
  base: string,
  path: string,
  options: { method?: string; headers?: Record<string, string>; body?: string } = {}
): Promise<Call> {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const req = request(`${base}${path}`, {
      method: options.method ?? 'POST',
      headers: { 'content-type': 'application/json', ...options.headers },
      // A fresh connection for every call. With Node's shared keep-alive agent, a call could
      // be sent on a socket the gateway had just closed after the last one, which under load
      // (as in CI) surfaces as a one-off "socket hang up" rather than the answer under test.
      agent: false,
    });
    req.on('response', (res) => {
      const chunks: Buffer[] = [];
      let firstChunkAt = -1;
      res.on('data', (chunk: Buffer) => {
        if (firstChunkAt < 0) firstChunkAt = Date.now() - started;
        chunks.push(chunk);
      });
      res.on('end', () =>
        resolve({
          status: res.statusCode ?? 0,
          headers: res.headers,
          body: Buffer.concat(chunks).toString('utf8'),
          bytes: Buffer.concat(chunks),
          firstChunkAt,
        })
      );
    });
    req.on('error', reject);
    req.end(options.body ?? '{"model":"m","messages":[]}');
  });
}

function recordingLog(): Logger & { lines: string[] } {
  const lines: string[] = [];
  const keep = (message: string, fields?: Record<string, unknown>) =>
    lines.push(`${message} ${JSON.stringify(fields ?? {})}`);
  return { lines, debug: keep, info: keep, warn: keep, error: keep };
}

const REAL_A = 'sk-ant-api03-REAL-KEY-OF-AGENT-A';
const REAL_B = 'sk-ant-oat01-REAL-TOKEN-OF-AGENT-B';

let upstream: Upstream;
let gateway: ProviderGateway;
let log: ReturnType<typeof recordingLog>;
/** The provider URLs the gateway chose; the stand-in answered them. */
let chosen: URL[];

/** A gateway whose calls reach the stand-in, recording the URL it chose. */
function makeGateway(deps: Partial<GatewayDeps> = {}): ProviderGateway {
  return new ProviderGateway({
    log,
    send: standInSend(
      () => upstream.url,
      (url) => chosen.push(url)
    ),
    ...deps,
  });
}

const ANTHROPIC = 'https://api.anthropic.com';
const OPENAI = 'https://api.openai.com';
const VERTEX_GLOBAL = 'https://aiplatform.googleapis.com';

function vertexRoute(): GatewayRoute {
  return {
    provider: 'vertex',
    upstream: VERTEX_GLOBAL,
    credential: async () => ({ header: 'authorization', value: 'Bearer fake-google-access-token' }),
    vertex: { project: 'p1', region: 'global' },
  };
}

function openaiKey(value: string): GatewayRoute {
  return {
    provider: 'openai',
    upstream: OPENAI,
    credential: async () => ({ header: 'authorization', value: `Bearer ${value}` }),
  };
}

function anthropicKey(value: string): GatewayRoute {
  return {
    provider: 'anthropic',
    upstream: ANTHROPIC,
    credential: async () => ({ header: 'x-api-key', value }),
  };
}

function anthropicBearer(value: string): GatewayRoute {
  return {
    provider: 'anthropic',
    upstream: ANTHROPIC,
    credential: async () => ({ header: 'authorization', value: `Bearer ${value}` }),
  };
}

beforeEach(async () => {
  upstream = new Upstream();
  await upstream.start();
  log = recordingLog();
  chosen = [];
  gateway = makeGateway();
  await gateway.start();
  gateway.setReady();
});

afterEach(async () => {
  await gateway.close();
  await upstream.stop();
});

describe('who may call', () => {
  it('refuses a call with no token, or one it never issued', async () => {
    expect((await call(gateway.endpoint, '/v1/messages')).status).toBe(401);
    expect(
      (
        await call(gateway.endpoint, '/v1/messages', {
          headers: { 'x-api-key': `${GATEWAY_TOKEN_PREFIX}made-up` },
        })
      ).status
    ).toBe(401);
    expect(
      (await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': REAL_A } })).status
    ).toBe(401);
    expect(upstream.seen).toHaveLength(0);
  });

  it('tells an unknown token to retry while the controller is still starting', async () => {
    const starting = makeGateway();
    await starting.start();
    try {
      const res = await call(starting.endpoint, '/v1/messages', {
        headers: { 'x-api-key': `${GATEWAY_TOKEN_PREFIX}not-yet` },
      });
      expect(res.status).toBe(503);
      expect(res.headers['retry-after']).toBe('1');
    } finally {
      await starting.close();
    }
  });

  it('a token works only for its own agent’s login', async () => {
    const tokenA = gateway.mint('agent-a', anthropicKey(REAL_A));
    gateway.mint('agent-b', anthropicBearer(REAL_B));
    await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': tokenA } });
    expect(upstream.seen).toHaveLength(1);
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
    expect(upstream.seen[0]!.headers.authorization).toBeUndefined();
  });

  it('stops a withdrawn login at once, and keeps the token across a change', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    gateway.update('agent-a', anthropicKey('sk-ant-api03-ROTATED'));
    await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(upstream.seen[0]!.headers['x-api-key']).toBe('sk-ant-api03-ROTATED');
    gateway.forget('agent-a');
    const after = await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(after.status).toBe(401);
    expect(upstream.seen).toHaveLength(1);
  });
});

describe('an agent removed from the box', () => {
  it('is refused at once, while its owner’s other agents on the same login keep working', async () => {
    // One person's login fronts both agents: removing one must not touch it.
    const removed = gateway.mint('agent-removed', anthropicKey(REAL_A));
    const kept = gateway.mint('agent-kept', anthropicKey(REAL_A));
    gateway.forget('agent-removed');

    const refused = await call(gateway.endpoint, '/v1/messages', {
      headers: { 'x-api-key': removed },
    });
    expect(refused.status).toBe(401);
    expect(upstream.seen).toHaveLength(0);

    const served = await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': kept } });
    expect(served.status).toBe(200);
    expect(upstream.seen).toHaveLength(1);
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
    expect(gateway.has('agent-removed')).toBe(false);
  });
});

describe('what reaches the provider', () => {
  it('swaps an API key: the provider sees the real key, never the opaque token', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const res = await call(gateway.endpoint, '/v1/messages', {
      headers: { 'x-api-key': token, 'anthropic-version': '2023-06-01', cookie: 'c=1' },
      body: '{"model":"m","messages":[{"role":"user","content":"hi"}]}',
    });
    expect(res.status).toBe(200);
    const seen = upstream.seen[0]!;
    expect(seen.method).toBe('POST');
    expect(seen.path).toBe('/v1/messages');
    expect(seen.headers['x-api-key']).toBe(REAL_A);
    expect(seen.headers['anthropic-version']).toBe('2023-06-01');
    expect(seen.headers.cookie).toBeUndefined();
    expect(JSON.stringify(seen.headers)).not.toContain(GATEWAY_TOKEN_PREFIX);
    expect(seen.body).toContain('"content":"hi"');
    // The provider's cookie doesn't come back to the agent.
    expect(res.headers['set-cookie']).toBeUndefined();
  });

  it('swaps a setup-token sent as a bearer', async () => {
    const token = gateway.mint('agent-b', anthropicBearer(REAL_B));
    await call(gateway.endpoint, '/v1/messages', {
      headers: { authorization: `Bearer ${token}`, 'anthropic-beta': 'oauth-2025-04-20' },
    });
    const seen = upstream.seen[0]!;
    expect(seen.headers.authorization).toBe(`Bearer ${REAL_B}`);
    expect(seen.headers['anthropic-beta']).toBe('oauth-2025-04-20');
  });

  it('adds the OAuth beta flag a setup token needs when the CLI does not send it', async () => {
    // Claude Code 2.1.308 on ANTHROPIC_AUTH_TOKEN sends its own flags but not this one.
    const token = gateway.mint('agent-b', {
      ...anthropicBearer(REAL_B),
      anthropicBetas: ['oauth-2025-04-20'],
    });
    await call(gateway.endpoint, '/v1/messages', {
      headers: {
        authorization: `Bearer ${token}`,
        'anthropic-beta': 'claude-code-20250219,interleaved-thinking-2025-05-14',
      },
    });
    await call(gateway.endpoint, '/v1/messages', {
      headers: { authorization: `Bearer ${token}` },
    });
    await call(gateway.endpoint, '/v1/messages', {
      headers: { authorization: `Bearer ${token}`, 'anthropic-beta': 'oauth-2025-04-20' },
    });
    expect(upstream.seen.map((seen) => seen.headers['anthropic-beta'])).toEqual([
      'claude-code-20250219,interleaved-thinking-2025-05-14,oauth-2025-04-20',
      'oauth-2025-04-20',
      'oauth-2025-04-20',
    ]);
    expect(upstream.seen[0]!.headers.authorization).toBe(`Bearer ${REAL_B}`);
  });

  it('adds no beta flag to a route that names none', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(upstream.seen[0]!.headers['anthropic-beta']).toBeUndefined();
  });

  it('takes Anthropic beta flags on an Anthropic route only', () => {
    expect(() =>
      gateway.mint('agent-o', { ...openaiKey(REAL_A), anthropicBetas: ['oauth-2025-04-20'] })
    ).toThrow('takes no Anthropic beta flags');
  });

  it('sends the call to the provider’s own host only', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(chosen.map((url) => url.href)).toEqual(['https://api.anthropic.com/v1/messages']);
  });

  it('keeps only the query parameters each provider needs, and drops the rest', async () => {
    const anthropic = gateway.mint('agent-a', anthropicKey(REAL_A));
    const openai = gateway.mint('agent-o', openaiKey('sk-proj-REAL'));
    const vertex = gateway.mint('agent-v', vertexRoute());
    const predict =
      '/v1/projects/p1/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    await call(gateway.endpoint, '/v1/messages?beta=true&key=AIza-x&beta=false', {
      headers: { 'x-api-key': anthropic },
    });
    await call(gateway.endpoint, '/v1/responses?organization=org-other', {
      headers: { authorization: `Bearer ${openai}` },
    });
    await call(baseUrlWithToken(gateway.endpoint, vertex), `${predict}?alt=sse&key=AIza-x`);
    await call(baseUrlWithToken(gateway.endpoint, vertex), `${predict}?alt=media`);
    expect(upstream.seen.map((s) => s.path)).toEqual([
      '/v1/messages?beta=true',
      '/v1/responses',
      `${predict}?alt=sse`,
      predict,
    ]);
  });

  it('passes on only the headers each provider’s CLI needs: never one choosing another account or project', async () => {
    const steering = {
      'openai-organization': 'org-OTHER',
      'openai-project': 'proj_OTHER',
      'x-goog-user-project': 'other-billing-project',
      'x-forwarded-for': '10.0.0.1',
      'x-custom-anything': 'x',
      cookie: 'c=1',
    };
    const predict =
      '/v1/projects/p1/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    const anthropic = gateway.mint('agent-a', anthropicKey(REAL_A));
    const openai = gateway.mint('agent-o', openaiKey('sk-proj-REAL'));
    const vertex = gateway.mint('agent-v', vertexRoute());
    await call(gateway.endpoint, '/v1/messages', {
      headers: {
        ...steering,
        'x-api-key': anthropic,
        'anthropic-version': '2023-06-01',
        'x-stainless-lang': 'js',
      },
    });
    await call(gateway.endpoint, '/v1/responses', {
      headers: {
        ...steering,
        authorization: `Bearer ${openai}`,
        'openai-beta': 'responses=experimental',
        originator: 'codex_cli_rs',
      },
    });
    await call(baseUrlWithToken(gateway.endpoint, vertex), predict, {
      headers: { ...steering, 'anthropic-beta': 'b' },
    });
    expect(upstream.seen).toHaveLength(3);
    for (const seen of upstream.seen) {
      for (const name of Object.keys(steering)) expect(seen.headers[name]).toBeUndefined();
      expect(seen.headers['content-type']).toBe('application/json');
    }
    expect(upstream.seen[0]!.headers['anthropic-version']).toBe('2023-06-01');
    expect(upstream.seen[0]!.headers['x-stainless-lang']).toBe('js');
    expect(upstream.seen[1]!.headers['openai-beta']).toBe('responses=experimental');
    expect(upstream.seen[1]!.headers.originator).toBe('codex_cli_rs');
    expect(upstream.seen[1]!.headers.authorization).toBe('Bearer sk-proj-REAL');
    expect(upstream.seen[2]!.headers['anthropic-beta']).toBe('b');
    expect(upstream.seen[2]!.headers.authorization).toBe('Bearer fake-google-access-token');
  });

  it('streams the answer as it comes, not once it ends', async () => {
    upstream.respond = async (res) => {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.write('event: message_start\ndata: {}\n\n');
      await delay(400);
      res.end('event: message_stop\ndata: {}\n\n');
    };
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const res = await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(res.body).toBe('event: message_start\ndata: {}\n\nevent: message_stop\ndata: {}\n\n');
    expect(res.headers['content-type']).toBe('text/event-stream');
    expect(res.firstChunkAt).toBeLessThan(300);
  });

  it('passes the provider’s own errors back unchanged', async () => {
    upstream.respond = (res) => {
      res.writeHead(529, { 'content-type': 'application/json' });
      res.end('{"type":"error","error":{"type":"overloaded_error"}}');
    };
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const res = await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(res.status).toBe(529);
    expect(res.body).toContain('overloaded_error');
  });
});

describe('Codex on a ChatGPT sign-in', () => {
  const CHATGPT = 'https://chatgpt.com';
  const RESPONSES = '/backend-api/codex/responses';

  /** A sign-in whose access token renews: `refused` is the token the backend no longer takes. */
  function chatgptRoute() {
    const state = { access: 'ACCESS-1', refreshes: 0 };
    const route: GatewayRoute = {
      provider: 'chatgpt',
      upstream: CHATGPT,
      credential: async () => ({
        header: 'authorization',
        value: `Bearer ${state.access}`,
        extra: { 'chatgpt-account-id': 'acct-REAL' },
      }),
      rejected: async (value) => {
        if (value !== `Bearer ${state.access}`) return;
        state.refreshes += 1;
        state.access = `ACCESS-${state.refreshes + 1}`;
      },
    };
    return { route, state };
  }

  it('forwards Codex’s call to the ChatGPT backend with the real token and the login’s account', async () => {
    const { route } = chatgptRoute();
    const token = gateway.mint('agent-c', route);
    const answer = await call(gateway.endpoint, RESPONSES, {
      headers: {
        authorization: `Bearer ${token}`,
        accept: 'text/event-stream',
        originator: 'codex_exec',
        'session-id': 's-1',
        'x-client-request-id': 'r-1',
        'x-codex-window-id': 'w-1',
        'x-openai-internal-codex-responses-lite': 'true',
        // The agent can't pick another account, organisation or credential.
        'chatgpt-account-id': 'acct-OTHER',
        'openai-organization': 'org-OTHER',
        cookie: 'c=1',
      },
      body: '{"model":"m","input":[]}',
    });
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${CHATGPT}${RESPONSES}`]);
    const seen = upstream.seen[0]!;
    expect(seen.body).toBe('{"model":"m","input":[]}');
    expect(seen.headers).toMatchObject({
      authorization: 'Bearer ACCESS-1',
      'chatgpt-account-id': 'acct-REAL',
      accept: 'text/event-stream',
      originator: 'codex_exec',
      'session-id': 's-1',
      'x-client-request-id': 'r-1',
      'x-codex-window-id': 'w-1',
      'x-openai-internal-codex-responses-lite': 'true',
    });
    expect(seen.headers['openai-organization']).toBeUndefined();
    expect(seen.headers.cookie).toBeUndefined();
    expect(JSON.stringify(seen.headers)).not.toContain(token);
  });

  it('serves Pi’s call: its token in the base URL, its placeholder token and account dropped, its zstd body as sent', async () => {
    const { route } = chatgptRoute();
    const token = gateway.mint('agent-p', route);
    const body = Buffer.from([0x28, 0xb5, 0x2f, 0xfd, 0x00, 0x58, 0x01, 0x02, 0x03]).toString(
      'latin1'
    );
    const answer = await call(
      `${baseUrlWithToken(gateway.endpoint, token)}/backend-api`,
      '/codex/responses',
      {
        headers: {
          authorization: 'Bearer placeholder.not-a-token.switch',
          'chatgpt-account-id': 'switch-gateway',
          'content-encoding': 'zstd',
          originator: 'pi',
          'openai-beta': 'responses=experimental',
          'session-id': 's-1',
        },
        body,
      }
    );
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${CHATGPT}${RESPONSES}`]);
    const seen = upstream.seen[0]!;
    expect(seen.headers).toMatchObject({
      authorization: 'Bearer ACCESS-1',
      'chatgpt-account-id': 'acct-REAL',
      'content-encoding': 'zstd',
      originator: 'pi',
    });
    expect(seen.body).toBe(body);
    expect(JSON.stringify(seen)).not.toContain('placeholder');
    expect(JSON.stringify(seen)).not.toContain(GATEWAY_TOKEN_PREFIX);
  });

  it('renews a refused token once and sends the same call again, never the old token twice', async () => {
    const { route, state } = chatgptRoute();
    upstream.respond = (res) => {
      const auth = upstream.seen.at(-1)!.headers.authorization;
      res.writeHead(auth === `Bearer ${state.access}` && state.refreshes > 0 ? 200 : 401, {
        'content-type': 'application/json',
      });
      res.end(auth === 'Bearer ACCESS-1' ? '{"error":"expired"}' : '{"ok":true}');
    };
    const token = gateway.mint('agent-c', route);
    const answer = await call(gateway.endpoint, RESPONSES, {
      headers: { authorization: `Bearer ${token}` },
      body: '{"model":"m","input":["held"]}',
    });
    expect(answer.status).toBe(200);
    expect(answer.body).toBe('{"ok":true}');
    expect(state.refreshes).toBe(1);
    expect(upstream.seen.map((seen) => seen.headers.authorization)).toEqual([
      'Bearer ACCESS-1',
      'Bearer ACCESS-2',
    ]);
    expect(upstream.seen.map((seen) => seen.body)).toEqual([
      '{"model":"m","input":["held"]}',
      '{"model":"m","input":["held"]}',
    ]);
  });

  it('passes a second refusal back as it came, and says so when the sign-in can’t be renewed', async () => {
    const { route } = chatgptRoute();
    upstream.respond = (res) => {
      res.writeHead(401, { 'content-type': 'application/json' });
      res.end('{"error":"still refused"}');
    };
    const token = gateway.mint('agent-c', route);
    const twice = await call(gateway.endpoint, RESPONSES, {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(twice.status).toBe(401);
    expect(twice.body).toBe('{"error":"still refused"}');
    expect(upstream.seen).toHaveLength(2);
    gateway.update('agent-c', {
      ...route,
      rejected: async () => {
        throw new Error('rt-SECRET refused');
      },
    });
    const failed = await call(gateway.endpoint, RESPONSES, {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(failed.status).toBe(502);
    expect(log.lines.join('\n')).not.toContain('SECRET');
  });

  it('holds a renewable call’s body to the size limit too', async () => {
    await gateway.close();
    gateway = makeGateway({ limits: { maxBodyBytes: 64 } });
    await gateway.start();
    gateway.setReady();
    const token = gateway.mint('agent-c', chatgptRoute().route);
    const answer = await call(gateway.endpoint, RESPONSES, {
      headers: { authorization: `Bearer ${token}`, 'transfer-encoding': 'chunked' },
      body: 'x'.repeat(200),
    });
    expect(answer.status).toBe(413);
    expect(upstream.seen).toHaveLength(0);
  });

  it('forwards only Codex’s own backend routes', async () => {
    const token = gateway.mint('agent-c', chatgptRoute().route);
    for (const path of ['/backend-api/conversation', '/backend-api/codex/models', '/v1/responses'])
      expect(
        (await call(gateway.endpoint, path, { headers: { authorization: `Bearer ${token}` } }))
          .status
      ).toBe(403);
    expect(
      (
        await call(gateway.endpoint, '/backend-api/codex/responses/compact', {
          headers: { authorization: `Bearer ${token}` },
        })
      ).status
    ).toBe(200);
  });
});

describe('OpenCode on an OpenCode Go key', () => {
  const GO = 'https://opencode.ai';
  const KEY = 'oc_sk_REAL-KEY-OF-AGENT-G';
  const goRoute: GatewayRoute = {
    provider: 'opencode-go',
    upstream: GO,
    credential: async () => ({ header: 'authorization', value: KEY }),
  };

  it.each([
    ['/chat/completions', 'authorization', 'POST', '/inference/go/openai/v1/chat/completions'],
    ['/responses', 'authorization', 'POST', '/inference/go/openai/v1/responses'],
    ['/messages', 'x-api-key', 'POST', '/inference/go/anthropic/v1/messages'],
    // Pi's Anthropic SDK, which adds `/v1` to its base URL; its `beta=true` goes nowhere.
    ['/v1/messages?beta=true', 'x-api-key', 'POST', '/inference/go/anthropic/v1/messages'],
    [
      '/models/gemini-x:streamGenerateContent?alt=sse&key=other',
      'x-goog-api-key',
      'POST',
      '/inference/go/google/v1beta/models/gemini-x:streamGenerateContent?alt=sse',
    ],
    ['/models', 'authorization', 'GET', '/inference/go/v1/models'],
  ] as const)(
    'sends %s, with the token in %s, on to its own path on opencode.ai with the real key there',
    async (path, keyIn, method, upstreamPath) => {
      const token = gateway.mint('agent-g', goRoute);
      const answer = await call(gateway.endpoint, path, {
        method,
        // A GET carries no body: Node sends one unframed, which the stand-in can't read.
        ...(method === 'GET' ? { body: '' } : {}),
        headers: {
          [keyIn]: keyIn === 'authorization' ? `Bearer ${token}` : token,
          'user-agent': 'opencode/1.19.6',
          'x-opencode-session': 'ses_1',
          'x-opencode-project': 'prj_1',
          'anthropic-version': '2023-06-01',
          'anthropic-beta': 'interleaved-thinking-2025-05-14',
          // Nothing the agent sets reaches the provider beyond what OpenCode needs.
          'x-session-affinity': 'other',
          cookie: 'c=1',
        },
      });
      expect(answer.status).toBe(200);
      expect(chosen.map(String)).toEqual([`${GO}${upstreamPath}`]);
      const seen = upstream.seen[0]!;
      expect(seen.headers[keyIn]).toBe(keyIn === 'authorization' ? `Bearer ${KEY}` : KEY);
      // The key goes only in the header its route's SDK uses.
      for (const other of ['authorization', 'x-api-key', 'x-goog-api-key'])
        if (other !== keyIn) expect(seen.headers[other]).toBeUndefined();
      expect(seen.headers).toMatchObject({
        'user-agent': 'opencode/1.19.6',
        'x-opencode-session': 'ses_1',
        'x-opencode-project': 'prj_1',
        'anthropic-version': '2023-06-01',
        'anthropic-beta': 'interleaved-thinking-2025-05-14',
      });
      expect(seen.headers['x-session-affinity']).toBeUndefined();
      expect(seen.headers.cookie).toBeUndefined();
      expect(JSON.stringify(seen.headers)).not.toContain(token);
    }
  );

  it('refuses every other path, and its own paths on opencode.ai called directly', async () => {
    const token = gateway.mint('agent-g', goRoute);
    for (const path of [
      '/v1/usage',
      '/inference/go/openai/v1/chat/completions',
      '/zen/v1/chat/completions',
      '/v1/chat/completions',
      '/v1/messages/count_tokens',
      '/models/gemini-x:countTokens',
      '/models/a/b:streamGenerateContent',
      '/chat/completions/x',
    ])
      expect(
        (await call(gateway.endpoint, path, { headers: { authorization: `Bearer ${token}` } }))
          .status
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });

  it('keeps one agent’s token to its own login', async () => {
    gateway.mint('agent-g', goRoute);
    const other = gateway.mint('agent-a', anthropicKey(REAL_A));
    expect(
      (
        await call(gateway.endpoint, '/chat/completions', {
          headers: { authorization: `Bearer ${other}` },
        })
      ).status
    ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });
});

/** A route on a provider that takes the login's bare key, each route putting it in its own header. */
function bareKey(provider: GatewayProvider, key: string, upstream = upstreamFor(provider)) {
  return {
    provider,
    upstream,
    credential: async () => ({ header: 'authorization', value: key }),
  } satisfies GatewayRoute;
}

/** A call with no body, as a GET is sent. */
const GET = { method: 'GET', body: '' } as const;

describe('xAI, OpenRouter and Groq on a model key', () => {
  const KEY = 'xai-REAL-KEY-OF-AGENT';
  const cases = [
    [
      'xai',
      'https://api.x.ai',
      [
        ['POST', '/v1/chat/completions'],
        ['POST', '/v1/responses'],
        ['GET', '/v1/models'],
      ],
    ],
    [
      'openrouter',
      'https://openrouter.ai',
      [
        ['POST', '/api/v1/chat/completions'],
        ['GET', '/api/v1/models'],
        ['GET', '/api/v1/models/user'],
      ],
    ],
    [
      'groq',
      'https://api.groq.com',
      [
        ['POST', '/openai/v1/chat/completions'],
        ['GET', '/openai/v1/models'],
      ],
    ],
  ] as const;

  it.each(cases)(
    'forwards each %s route to %s with the real key as a bearer token',
    async (provider, host, routes) => {
      expect(upstreamFor(provider)).toBe(host);
      const token = gateway.mint('agent-k', bareKey(provider, KEY));
      for (const [method, path] of routes) {
        const answer = await call(gateway.endpoint, `${path}?organization=other&key=x`, {
          method,
          ...(method === 'GET' ? { body: '' } : {}),
          headers: {
            authorization: `Bearer ${token}`,
            'user-agent': 'cli/1.0',
            'x-stainless-lang': 'js',
            'openai-organization': 'org-OTHER',
            'x-api-key': 'other',
            cookie: 'c=1',
          },
        });
        expect(answer.status, path).toBe(200);
      }
      expect(chosen.map(String)).toEqual(routes.map(([, path]) => `${host}${path}`));
      for (const seen of upstream.seen) {
        expect(seen.headers.authorization).toBe(`Bearer ${KEY}`);
        expect(seen.headers['user-agent']).toBe('cli/1.0');
        expect(seen.headers['x-stainless-lang']).toBe('js');
        for (const dropped of ['openai-organization', 'x-api-key', 'x-goog-api-key', 'cookie'])
          expect(seen.headers[dropped]).toBeUndefined();
        expect(JSON.stringify(seen)).not.toContain(GATEWAY_TOKEN_PREFIX);
      }
    }
  );

  it.each(cases)(
    'refuses %s any other path or method, and another provider’s routes',
    async (provider, _host, routes) => {
      const token = gateway.mint('agent-k', bareKey(provider, KEY));
      const headers = { authorization: `Bearer ${token}` };
      const others: [string, string][] = [
        ['POST', '/v1/files'],
        ['GET', '/v1/api-key'],
        ['GET', '/api/v1/credits'],
        ['GET', '/api/v1/keys'],
        ['GET', '/api/v1/models/user'],
        ['POST', '/api/v1/models/user'],
        ['GET', '/api/v1/models/user%2f..%2fkeys'],
        ['GET', '/api/v1/models/other'],
        ['POST', '/openai/v1/batches'],
        ['POST', '/openai/v1/files'],
        ['POST', '/v1/messages'],
        ['POST', '/v1beta/openai/chat/completions'],
        ['POST', '/chat/completions'],
      ];
      for (const [method, path] of routes) {
        others.push([method === 'GET' ? 'POST' : 'GET', path]);
        others.push([method, `${path}/x`]);
        others.push([method, `${path}%2f..%2fkeys`]);
      }
      const own = new Set(routes.map(([method, path]) => `${method} ${path}`));
      for (const [method, path] of others) {
        if (own.has(`${method} ${path}`)) continue;
        const answer = await call(gateway.endpoint, path, {
          method,
          ...(method === 'GET' ? { body: '' } : {}),
          headers,
        });
        expect(answer.status, `${method} ${path}`).toBe(403);
      }
      expect(upstream.seen).toEqual([]);
    }
  );

  it('passes on OpenRouter’s app attribution and session, and only to OpenRouter', async () => {
    const attribution = {
      'http-referer': 'https://example.com',
      'x-title': 'Switch',
      'x-session-id': 'session-1',
    };
    const openrouter = gateway.mint('agent-r', bareKey('openrouter', KEY));
    const groq = gateway.mint('agent-g', bareKey('groq', KEY));
    await call(gateway.endpoint, '/api/v1/chat/completions', {
      headers: { authorization: `Bearer ${openrouter}`, ...attribution },
    });
    await call(gateway.endpoint, '/openai/v1/chat/completions', {
      headers: { authorization: `Bearer ${groq}`, ...attribution },
    });
    expect(upstream.seen[0]!.headers).toMatchObject(attribution);
    expect(upstream.seen[1]!.headers['http-referer']).toBeUndefined();
    expect(upstream.seen[1]!.headers['x-title']).toBeUndefined();
    expect(upstream.seen[1]!.headers['x-session-id']).toBeUndefined();
  });

  it('fronts each only to its own host', () => {
    expect(() => gateway.mint('agent-k', bareKey('xai', KEY, 'https://openrouter.ai'))).toThrow(
      'only to its own API host'
    );
    expect(() =>
      gateway.mint('agent-k', bareKey('groq', KEY, 'https://api.groq.com/openai'))
    ).toThrow('only to its own API host');
    expect(() =>
      gateway.mint('agent-k', bareKey('openrouter', KEY, 'https://openrouter.ai.attacker.example'))
    ).toThrow('only to its own API host');
    expect(() =>
      gateway.mint('agent-k', { ...bareKey('xai', KEY), bedrock: { region: 'us-east-1' } })
    ).toThrow();
  });

  it('streams an SSE answer through unchanged, as it comes', async () => {
    const events = 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n';
    upstream.respond = async (res) => {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.write(events);
      await delay(400);
      res.end('data: [DONE]\n\n');
    };
    const token = gateway.mint('agent-k', bareKey('xai', KEY));
    const answer = await call(gateway.endpoint, '/v1/chat/completions', {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(answer.body).toBe(`${events}data: [DONE]\n\n`);
    expect(answer.headers['content-type']).toBe('text/event-stream');
    expect(answer.firstChunkAt).toBeLessThan(300);
  });
});

describe('the Gemini API on a model key', () => {
  const GEMINI = 'https://generativelanguage.googleapis.com';
  const KEY = 'AIza-REAL-KEY-OF-AGENT';

  it.each([
    ['POST', '/v1beta/models/gemini-2.5-pro:generateContent', ''],
    ['POST', '/v1beta/models/gemini-2.5-flash:streamGenerateContent', '?alt=sse'],
    ['POST', '/v1beta/models/gemini-2.5-pro:countTokens', ''],
    ['GET', '/v1beta/models', '?pageSize=50&pageToken=next-page'],
  ] as const)(
    'forwards native %s %s with the real key in x-goog-api-key',
    async (method, path, kept) => {
      expect(upstreamFor('gemini')).toBe(GEMINI);
      const token = gateway.mint('agent-m', bareKey('gemini', KEY));
      const query = kept ? `${kept}&key=AIza-OTHER` : '?key=AIza-OTHER';
      const answer = await call(gateway.endpoint, `${path}${query}`, {
        method,
        ...(method === 'GET' ? { body: '' } : {}),
        headers: {
          'x-goog-api-key': token,
          'x-goog-api-client': 'google-genai-sdk/1.0',
          'x-goog-user-project': 'other-billing-project',
          authorization: 'Bearer other',
        },
      });
      expect(answer.status).toBe(200);
      expect(chosen.map(String)).toEqual([`${GEMINI}${path}${kept}`]);
      const seen = upstream.seen[0]!;
      expect(seen.headers['x-goog-api-key']).toBe(KEY);
      expect(seen.headers['x-goog-api-client']).toBe('google-genai-sdk/1.0');
      expect(seen.headers.authorization).toBeUndefined();
      expect(seen.headers['x-goog-user-project']).toBeUndefined();
      expect(seen.path).not.toContain('key=');
      expect(JSON.stringify(seen)).not.toContain(GATEWAY_TOKEN_PREFIX);
    }
  );

  it.each([
    ['POST', '/v1beta/openai/chat/completions'],
    ['GET', '/v1beta/openai/models'],
  ] as const)(
    'forwards OpenAI-shaped %s %s with the real key as a bearer token',
    async (method, path) => {
      const token = gateway.mint('agent-m', bareKey('gemini', KEY));
      const answer = await call(gateway.endpoint, path, {
        method,
        ...(method === 'GET' ? { body: '' } : {}),
        headers: { authorization: `Bearer ${token}` },
      });
      expect(answer.status).toBe(200);
      expect(chosen.map(String)).toEqual([`${GEMINI}${path}`]);
      expect(upstream.seen[0]!.headers.authorization).toBe(`Bearer ${KEY}`);
      expect(upstream.seen[0]!.headers['x-goog-api-key']).toBeUndefined();
    }
  );

  it('never takes the token from the query string', async () => {
    const token = gateway.mint('agent-m', bareKey('gemini', KEY));
    const answer = await call(
      gateway.endpoint,
      `/v1beta/models/gemini-2.5-pro:generateContent?key=${token}`
    );
    expect(answer.status).toBe(401);
    expect(upstream.seen).toEqual([]);
  });

  it('refuses every other path or method', async () => {
    const token = gateway.mint('agent-m', bareKey('gemini', KEY));
    for (const [method, path] of [
      ['POST', '/v1beta/models/gemini-2.5-pro:embedContent'],
      ['POST', '/v1beta/models/gemini-2.5-pro:batchGenerateContent'],
      ['POST', '/v1/models/gemini-2.5-pro:generateContent'],
      ['POST', '/v1beta/models/a/b:generateContent'],
      ['POST', '/v1beta/models/a%2fb:generateContent'],
      ['POST', '/v1beta/tunedModels/t:generateContent'],
      ['POST', '/v1beta/files'],
      ['POST', '/v1beta/cachedContents'],
      ['GET', '/v1beta/models/gemini-2.5-pro:generateContent'],
      ['POST', '/v1beta/models'],
      ['GET', '/v1beta/models/gemini-2.5-pro'],
      ['POST', '/v1beta/openai/embeddings'],
      ['POST', '/v1/chat/completions'],
    ] as const)
      expect(
        (
          await call(gateway.endpoint, path, {
            method,
            ...(method === 'GET' ? { body: '' } : {}),
            headers: { 'x-goog-api-key': token },
          })
        ).status,
        `${method} ${path}`
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });

  it('streams an alt=sse answer through unchanged, as it comes', async () => {
    const first = 'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}\r\n\r\n';
    const last = 'data: {"candidates":[{"finishReason":"STOP"}]}\r\n\r\n';
    upstream.respond = async (res) => {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.write(first);
      await delay(400);
      res.end(last);
    };
    const token = gateway.mint('agent-m', bareKey('gemini', KEY));
    const answer = await call(
      gateway.endpoint,
      '/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse',
      { headers: { 'x-goog-api-key': token } }
    );
    expect(answer.body).toBe(`${first}${last}`);
    expect(answer.headers['content-type']).toBe('text/event-stream');
    expect(answer.firstChunkAt).toBeLessThan(300);
  });
});

describe('Gemini on Vertex AI', () => {
  const REGIONAL = 'https://europe-west1-aiplatform.googleapis.com';
  function regionalVertex(): GatewayRoute {
    return {
      ...vertexRoute(),
      upstream: REGIONAL,
      vertex: { project: 'p1', region: 'europe-west1' },
    };
  }

  it.each(['v1', 'v1beta1'])(
    'forwards a %s Gemini call for the login’s own project and region to its regional host',
    async (version) => {
      const token = gateway.mint('agent-v', regionalVertex());
      const path = `/${version}/projects/p1/locations/europe-west1/publishers/google/models/gemini-2.5-pro:streamGenerateContent`;
      const answer = await call(baseUrlWithToken(gateway.endpoint, token), `${path}?alt=sse&key=x`);
      expect(answer.status).toBe(200);
      expect(chosen.map(String)).toEqual([`${REGIONAL}${path}?alt=sse`]);
      expect(upstream.seen[0]!.headers.authorization).toBe('Bearer fake-google-access-token');
    }
  );

  it('forwards each Gemini method, and refuses another project, region, publisher or method', async () => {
    const token = gateway.mint('agent-v', regionalVertex());
    const headers = { authorization: `Bearer ${token}` };
    const base = '/v1/projects/p1/locations/europe-west1/publishers/google/models/gemini-2.5-pro';
    for (const method of ['generateContent', 'streamGenerateContent', 'countTokens'])
      expect((await call(gateway.endpoint, `${base}:${method}`, { headers })).status).toBe(200);
    for (const path of [
      '/v1/projects/p2/locations/europe-west1/publishers/google/models/gemini-2.5-pro:generateContent',
      '/v1/projects/p1/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent',
      '/v1/projects/p1/locations/global/publishers/google/models/gemini-2.5-pro:generateContent',
      '/v1/projects/p1/locations/europe-west1/publishers/meta/models/llama:generateContent',
      '/v1/projects/p1/locations/europe-west1/publishers/google/models/gemini-2.5-pro:predict',
      '/v1/projects/p1/locations/europe-west1/publishers/google/models/gemini-2.5-pro:embedContent',
      '/v1beta1/projects/p1/locations/europe-west1/publishers/anthropic/models/claude:rawPredict',
      '/v2/projects/p1/locations/europe-west1/publishers/google/models/gemini-2.5-pro:generateContent',
      '/v1/projects/p1/locations/europe-west1/endpoints/e1:generateContent',
    ])
      expect((await call(gateway.endpoint, path, { headers })).status, path).toBe(403);
    expect(upstream.seen).toHaveLength(3);
    expect(chosen.every((url) => url.origin === REGIONAL)).toBe(true);
  });

  it('fronts only a listed region, on that region’s host', () => {
    expect(() =>
      gateway.mint('agent-v', {
        ...vertexRoute(),
        vertex: { project: 'p1', region: 'mars-north1' },
        upstream: 'https://mars-north1-aiplatform.googleapis.com',
      })
    ).toThrow();
    expect(() =>
      gateway.mint('agent-v', { ...regionalVertex(), upstream: VERTEX_GLOBAL })
    ).toThrow();
  });
});

describe('Claude on a Vertex AI multi-region', () => {
  function multiRegion(region: 'us' | 'eu'): GatewayRoute {
    return {
      ...vertexRoute(),
      upstream: `https://aiplatform.${region}.rep.googleapis.com`,
      vertex: { project: 'p1', region },
    };
  }

  it.each(['us', 'eu'] as const)(
    'forwards Claude Code’s calls at %s to that multi-region’s own host',
    async (region) => {
      const host = `https://aiplatform.${region}.rep.googleapis.com`;
      expect(upstreamFor('vertex', { project: 'p1', region })).toBe(host);
      const token = gateway.mint('agent-v', multiRegion(region));
      const base = `/v1/projects/p1/locations/${region}/publishers/anthropic/models/claude-sonnet-5`;
      for (const method of ['streamRawPredict', 'rawPredict', 'countTokens'])
        expect(
          (await call(baseUrlWithToken(gateway.endpoint, token), `${base}:${method}`)).status,
          method
        ).toBe(200);
      expect(chosen.map(String)).toEqual(
        ['streamRawPredict', 'rawPredict', 'countTokens'].map((m) => `${host}${base}:${m}`)
      );
      expect(upstream.seen[0]!.headers.authorization).toBe('Bearer fake-google-access-token');
    }
  );

  it('refuses another location in the path, and another host for the login', async () => {
    const token = gateway.mint('agent-v', multiRegion('eu'));
    const base = baseUrlWithToken(gateway.endpoint, token);
    for (const location of ['us', 'global', 'europe-west1', 'EU', 'eu.rep'])
      expect(
        (
          await call(
            base,
            `/v1/projects/p1/locations/${location}/publishers/anthropic/models/claude-sonnet-5:rawPredict`
          )
        ).status,
        location
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
    for (const upstreamHost of [
      'https://aiplatform.us.rep.googleapis.com',
      'https://eu-aiplatform.googleapis.com',
      'https://aiplatform.eu.rep.googleapis.com.attacker.example',
      VERTEX_GLOBAL,
    ])
      expect(
        () => gateway.mint('agent-w', { ...multiRegion('eu'), upstream: upstreamHost }),
        upstreamHost
      ).toThrow('only to its own API host');
    for (const region of ['asia', 'US', 'eu.rep'])
      expect(
        () =>
          gateway.mint('agent-w', {
            ...vertexRoute(),
            upstream: `https://aiplatform.${region}.rep.googleapis.com`,
            vertex: { project: 'p1', region },
          }),
        region
      ).toThrow('not a Vertex AI region');
  });
});

describe('Amazon Bedrock on a Bedrock API key', () => {
  const KEY = 'ABSK-REAL-BEDROCK-KEY-OF-AGENT';
  const EU = 'https://bedrock-runtime.eu-central-1.amazonaws.com';
  const PROFILE = 'eu.anthropic.claude-sonnet-4-5-20250929-v1:0';
  const SENT = 'eu.anthropic.claude-sonnet-4-5-20250929-v1%3A0';
  function bedrockRoute(region = 'eu-central-1', upstream = EU): GatewayRoute {
    return { ...bareKey('bedrock', KEY, upstream), bedrock: { region } };
  }

  it.each(['converse', 'converse-stream', 'invoke', 'invoke-with-response-stream', 'count-tokens'])(
    'forwards %s to the login’s own region with the real key as a bearer token',
    async (operation) => {
      expect(upstreamFor('bedrock', { region: 'eu-central-1' })).toBe(EU);
      const token = gateway.mint('agent-b', bedrockRoute());
      for (const id of [PROFILE, SENT, 'eu.anthropic.claude-sonnet-4-5-20250929-v1%3a0'])
        expect(
          (
            await call(gateway.endpoint, `/model/${id}/${operation}?region=us-east-1`, {
              headers: { authorization: `Bearer ${token}` },
            })
          ).status
        ).toBe(200);
      const expected = `${EU}/model/${SENT}/${operation}`;
      expect(chosen.map(String)).toEqual([expected, expected, expected]);
      for (const seen of upstream.seen) {
        expect(seen.headers.authorization).toBe(`Bearer ${KEY}`);
        expect(JSON.stringify(seen)).not.toContain(GATEWAY_TOKEN_PREFIX);
      }
    }
  );

  describe('a route that drops a thinking block bound to another tool list (Junie’s)', () => {
    const OPUS = 'eu.anthropic.claude-opus-5-5';
    const BETA = 'thinking-binding-controls-2026-08-01';
    const junieRoute = (): GatewayRoute => ({
      ...bareKey('bedrock', KEY, EU),
      bedrock: { region: 'eu-central-1', dropMismatchedThinking: true },
    });

    it.each(['invoke', 'invoke-with-response-stream'])(
      'has Bedrock drop such a block on %s, rather than refuse the call',
      async (operation) => {
        const token = gateway.mint('agent-j', junieRoute());
        const answer = await call(gateway.endpoint, `/model/${OPUS}/${operation}`, {
          headers: { authorization: `Bearer ${token}` },
          body: JSON.stringify({
            anthropic_version: 'bedrock-2023-05-31',
            anthropic_beta: ['context-1m-2025-08-07'],
            thinking: { type: 'adaptive' },
            messages: [{ role: 'user', content: 'hello' }],
          }),
        });
        expect(answer.status).toBe(200);
        const sent = JSON.parse(upstream.seen[0]!.body) as Record<string, unknown>;
        expect(sent.thinking).toEqual({
          type: 'adaptive',
          block_binding: { prefix_mismatch_behavior: 'drop_block' },
        });
        expect(sent.anthropic_beta).toEqual(['context-1m-2025-08-07', BETA]);
        expect(sent.messages).toEqual([{ role: 'user', content: 'hello' }]);
        expect(Number(upstream.seen[0]!.headers['content-length'])).toBe(
          Buffer.byteLength(upstream.seen[0]!.body)
        );
      }
    );

    it('leaves a call without adaptive thinking, or on another operation, as it came', async () => {
      const token = gateway.mint('agent-j', junieRoute());
      const bodies = [
        JSON.stringify({ messages: [], thinking: { type: 'enabled', budget_tokens: 1024 } }),
        JSON.stringify({ messages: [] }),
        'not json',
      ];
      for (const body of bodies)
        await call(gateway.endpoint, `/model/${OPUS}/invoke`, {
          headers: { authorization: `Bearer ${token}` },
          body,
        });
      await call(gateway.endpoint, `/model/${OPUS}/converse`, {
        headers: { authorization: `Bearer ${token}` },
        body: JSON.stringify({ messages: [], thinking: { type: 'adaptive' } }),
      });
      expect(upstream.seen.map((seen) => seen.body)).toEqual([
        ...bodies,
        JSON.stringify({ messages: [], thinking: { type: 'adaptive' } }),
      ]);
    });

    it('changes nothing on a route that does not ask for it', async () => {
      const token = gateway.mint('agent-b', bedrockRoute());
      const body = JSON.stringify({ messages: [], thinking: { type: 'adaptive' } });
      await call(gateway.endpoint, `/model/${OPUS}/invoke`, {
        headers: { authorization: `Bearer ${token}` },
        body,
      });
      expect(upstream.seen[0]!.body).toBe(body);
    });
  });

  it('serves Claude Code with its own Bedrock auth skipped, through a token in the base URL', async () => {
    const token = gateway.mint('agent-b', bedrockRoute());
    const answer = await call(
      baseUrlWithToken(gateway.endpoint, token),
      `/model/${SENT}/invoke-with-response-stream`,
      { headers: { accept: 'application/vnd.amazon.eventstream' } }
    );
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${EU}/model/${SENT}/invoke-with-response-stream`]);
    expect(upstream.seen[0]!.headers.authorization).toBe(`Bearer ${KEY}`);
    expect(upstream.seen[0]!.headers.accept).toBe('application/vnd.amazon.eventstream');
  });

  it('forwards Mistral Vibe’s Messages call to the runtime’s `/anthropic` route, the key as a bearer token', async () => {
    const token = gateway.mint('agent-b', bedrockRoute());
    const answer = await call(gateway.endpoint, '/anthropic/v1/messages', {
      headers: {
        'x-api-key': token,
        'anthropic-version': '2023-06-01',
        'x-vibe-session-id': 'session-1',
      },
      body: JSON.stringify({ model: PROFILE, max_tokens: 10, messages: [] }),
    });
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${EU}/anthropic/v1/messages`]);
    const seen = upstream.seen[0]!;
    expect(seen.headers.authorization).toBe(`Bearer ${KEY}`);
    expect(seen.headers['anthropic-version']).toBe('2023-06-01');
    expect(seen.headers['x-api-key']).toBeUndefined();
    expect(seen.headers['x-vibe-session-id']).toBeUndefined();
    for (const path of [
      '/anthropic/v1/messages/count_tokens',
      '/anthropic/v1/models',
      '/v1/messages',
    ])
      expect((await call(gateway.endpoint, path, { headers: { 'x-api-key': token } })).status).toBe(
        403
      );
  });

  it('passes on how the answer is served, never a signature, session token or guardrail', async () => {
    const token = gateway.mint('agent-b', bedrockRoute());
    await call(gateway.endpoint, `/model/${SENT}/invoke`, {
      headers: {
        authorization: `Bearer ${token}`,
        'x-amzn-bedrock-accept': 'application/json',
        'x-amzn-bedrock-performanceconfig-latency': 'optimized',
        'amz-sdk-invocation-id': 'inv-1',
        'x-amz-user-agent': 'aws-sdk-js/3',
        'x-amz-date': '20260101T000000Z',
        'x-amz-security-token': 'other-session',
        'x-amz-content-sha256': 'abc',
        'x-amzn-bedrock-guardrailidentifier': 'gr-other',
      },
    });
    const seen = upstream.seen[0]!;
    expect(seen.headers).toMatchObject({
      'x-amzn-bedrock-accept': 'application/json',
      'x-amzn-bedrock-performanceconfig-latency': 'optimized',
      'amz-sdk-invocation-id': 'inv-1',
      'x-amz-user-agent': 'aws-sdk-js/3',
    });
    for (const dropped of [
      'x-amz-date',
      'x-amz-security-token',
      'x-amz-content-sha256',
      'x-amzn-bedrock-guardrailidentifier',
    ])
      expect(seen.headers[dropped]).toBeUndefined();
  });

  it('checks a model id decoded, and sends it on with only its `:` encoded', async () => {
    const token = gateway.mint('agent-b', bedrockRoute());
    const headers = { authorization: `Bearer ${token}` };
    for (const id of ['%61nthropic.claude-v2%3A1', 'anthropic%2Eclaude-v2:1'])
      expect((await call(gateway.endpoint, `/model/${id}/invoke`, { headers })).status).toBe(200);
    expect(chosen.map(String)).toEqual([
      `${EU}/model/anthropic.claude-v2%3A1/invoke`,
      `${EU}/model/anthropic.claude-v2%3A1/invoke`,
    ]);
  });

  it('refuses Claude Code’s inference profile listing cleanly, and serves its next call', async () => {
    const token = gateway.mint('agent-b', bedrockRoute());
    const base = baseUrlWithToken(gateway.endpoint, token);
    const listing = await call(
      base,
      '/inference-profiles?type=SYSTEM_DEFINED&maxResults=1000',
      GET
    );
    expect(listing.status).toBe(403);
    expect(listing.headers['content-type']).toBe('application/json');
    expect(JSON.parse(listing.body)).toMatchObject({ error: { type: 'gateway_error' } });
    expect(upstream.seen).toEqual([]);
    const next = await call(base, `/model/${PROFILE}/invoke-with-response-stream`);
    expect(next.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${EU}/model/${SENT}/invoke-with-response-stream`]);
  });

  it('refuses every other path, method, encoding or id', async () => {
    const token = gateway.mint('agent-b', bedrockRoute());
    const headers = { authorization: `Bearer ${token}` };
    for (const [method, path] of [
      ['GET', `/model/${SENT}/converse`],
      ['POST', `/model/${SENT}/invoke-async`],
      ['POST', `/model/${SENT}/converse/x`],
      ['GET', `/model/${SENT}/count-tokens`],
      ['POST', `/model/${SENT}/count-tokens/x`],
      ['POST', `/model/${SENT}/count_tokens`],
      ['POST', `/model/${SENT}/count-tokens%2f..%2finvoke`],
      ['POST', '/model//converse'],
      ['POST', '/model/-x/converse'],
      ['POST', `/model/${'a'.repeat(300)}/converse`],
      ['POST', '/model/arn%3Aaws%3Abedrock%3Aus-east-1%3A123%3Ainference-profile%2Fus.x/converse'],
      ['POST', '/model/arn:aws:bedrock:us-east-1:123:inference-profile/us.x/converse'],
      ['POST', '/model/a%5cb/converse'],
      ['POST', '/model/%2e%2e/converse'],
      ['POST', '/model/a%253A0/converse'],
      ['POST', '/model/a%20b/converse'],
      ['POST', '/model/a%ZZb/converse'],
      ['POST', '/model/a%25b/converse'],
      ['POST', '/model/a%00b/converse'],
      ['GET', '/foundation-models'],
      ['POST', '/guardrail/g1/version/1/apply'],
      ['POST', '/async-invoke'],
      ['POST', '/v1/chat/completions'],
    ] as const)
      expect(
        (
          await call(gateway.endpoint, path, {
            method,
            ...(method === 'GET' ? { body: '' } : {}),
            headers,
          })
        ).status,
        `${method} ${path}`
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });

  it('holds a login to its own region: another region’s host or an unlisted region is never fronted', () => {
    expect(() =>
      gateway.mint(
        'agent-b',
        bedrockRoute('eu-central-1', 'https://bedrock-runtime.us-east-1.amazonaws.com')
      )
    ).toThrow('only to its own API host');
    for (const region of ['eu-central-9', 'us-gov-west-1', 'cn-north-1', 'evil.example#', ''])
      expect(
        () =>
          gateway.mint(
            'agent-b',
            bedrockRoute(region, `https://bedrock-runtime.${region}.amazonaws.com`)
          ),
        region
      ).toThrow('not an Amazon Bedrock region');
    expect(() => gateway.mint('agent-b', { ...bedrockRoute(), bedrock: undefined })).toThrow(
      'needs its region'
    );
    expect(() => gateway.mint('agent-b', { ...bedrockRoute(), upstream: `${EU}/` })).toThrow();
    expect(() =>
      gateway.mint('agent-b', { ...bedrockRoute(), vertex: { project: 'p1', region: 'global' } })
    ).toThrow();
    expect(() =>
      gateway.mint('agent-a', { ...anthropicKey(REAL_A), bedrock: { region: 'eu-central-1' } })
    ).toThrow();
    expect(gateway.has('agent-b')).toBe(false);
    const us = 'https://bedrock-runtime.us-east-1.amazonaws.com';
    expect(gateway.mint('agent-b', bedrockRoute('us-east-1', us))).toMatch(/^swpg_/);
  });

  describe('an application inference profile ARN', () => {
    const ARN = 'arn:aws:bedrock:eu-central-1:111122223333:application-inference-profile/abc123';
    const ENCODED = encodeURIComponent(ARN);
    const bound = (profileArn = ARN): GatewayRoute => ({
      ...bedrockRoute(),
      bedrock: { region: 'eu-central-1', profileArn },
    });

    it('forwards the login’s own ARN, as Claude Code sends it, to the login’s region', async () => {
      const token = gateway.mint('agent-b', bound());
      const base = baseUrlWithToken(gateway.endpoint, token);
      for (const operation of ['invoke-with-response-stream', 'invoke', 'count-tokens'])
        expect((await call(base, `/model/${ENCODED}/${operation}`)).status, operation).toBe(200);
      // Lower-case escapes, and `:` left as it is, decode to the same ARN.
      const mixed = ARN.replace('/', '%2f');
      expect((await call(base, `/model/${mixed}/converse`)).status).toBe(200);
      expect(chosen.map(String)).toEqual([
        `${EU}/model/${ENCODED}/invoke-with-response-stream`,
        `${EU}/model/${ENCODED}/invoke`,
        `${EU}/model/${ENCODED}/count-tokens`,
        `${EU}/model/${ENCODED}/converse`,
      ]);
      expect(upstream.seen[0]!.headers.authorization).toBe(`Bearer ${KEY}`);
      // Model ids still go through beside it.
      expect((await call(base, `/model/${SENT}/invoke`)).status).toBe(200);
    });

    it('refuses any other ARN, encoding or path, even with an ARN bound', async () => {
      const token = gateway.mint('agent-b', bound());
      const headers = { authorization: `Bearer ${token}` };
      const other = (from: string, to: string) => encodeURIComponent(ARN.replace(from, to));
      for (const [method, path] of [
        ['POST', `/model/${other('abc123', 'abc124')}/invoke`],
        ['POST', `/model/${other('111122223333', '444455556666')}/invoke`],
        ['POST', `/model/${other('application-inference-profile', 'inference-profile')}/invoke`],
        ['POST', `/model/${encodeURIComponent(`${ARN}/x`)}/invoke`],
        ['POST', `/model/${encodeURIComponent(ARN).replace('%2F', '%252F')}/invoke`],
        ['POST', `/model/${ARN}/invoke`],
        ['POST', `/model/${ENCODED}/invoke-async`],
        ['GET', `/model/${ENCODED}/invoke`],
        ['POST', `/model/${ENCODED.replace('%2F', '%5C')}/invoke`],
        ['POST', `/model/${SENT}/invoke%2f..%2finvoke`],
        ['GET', `/inference-profiles/${ENCODED}`],
      ] as const)
        expect(
          (
            await call(gateway.endpoint, path, {
              method,
              ...(method === 'GET' ? { body: '' } : {}),
              headers,
            })
          ).status,
          `${method} ${path}`
        ).toBe(403);
      expect(upstream.seen).toEqual([]);
    });

    it('lets no other route take an encoded `/`, nor a login with no ARN bound take an ARN', async () => {
      const plain = gateway.mint('agent-b', bedrockRoute());
      expect(
        (
          await call(gateway.endpoint, `/model/${ENCODED}/invoke`, {
            headers: { authorization: `Bearer ${plain}` },
          })
        ).status
      ).toBe(403);
      // Vertex's model segment would match it, but no route but Bedrock's takes one.
      const vertex = gateway.mint('agent-v', vertexRoute());
      expect(
        (
          await call(
            baseUrlWithToken(gateway.endpoint, vertex),
            '/v1/projects/p1/locations/global/publishers/anthropic/models/a%2Fb:rawPredict'
          )
        ).status
      ).toBe(403);
      const anthropic = gateway.mint('agent-a', anthropicKey(REAL_A));
      expect(
        (
          await call(gateway.endpoint, '/v1/messages%2F..%2Fcount_tokens', {
            headers: { 'x-api-key': anthropic },
          })
        ).status
      ).toBe(403);
      expect(upstream.seen).toEqual([]);
    });

    it('binds only an application inference profile ARN in the route’s own region, and only for Bedrock', () => {
      for (const arn of [
        ARN.replace('eu-central-1', 'us-east-1'),
        ARN.replace('application-inference-profile', 'inference-profile'),
        ARN.replace('arn:aws:', 'arn:aws-cn:'),
        `${ARN}/x`,
        'eu.anthropic.claude-sonnet-5',
        '',
      ])
        expect(() => gateway.mint('agent-b', bound(arn)), arn).toThrow(
          'only an application inference profile ARN in its own region'
        );
      const MANTLE = 'https://bedrock-mantle.eu-central-1.api.aws';
      expect(() =>
        gateway.mint('agent-q', {
          ...bareKey('bedrock-mantle', KEY, MANTLE),
          bedrock: { region: 'eu-central-1', profileArn: ARN },
        })
      ).toThrow('only an application inference profile ARN in its own region');
      expect(gateway.has('agent-b')).toBe(false);
      expect(gateway.has('agent-q')).toBe(false);
    });
  });

  it('passes an AWS event stream back byte for byte, as it comes', async () => {
    // Two binary event-stream frames: prelude, headers and payload, with CRCs that aren't UTF-8.
    const frame1 = Buffer.from([0, 0, 0, 0x2f, 0, 0, 0, 0x10, 0xc3, 0x28, 0xff, 0xfe, 0x80, 0x81]);
    const frame2 = Buffer.from([0, 0, 0, 0x20, 0, 0, 0, 0x08, 0xe2, 0x82, 0x28, 0xf0, 0x90, 0x00]);
    upstream.respond = async (res) => {
      res.writeHead(200, { 'content-type': 'application/vnd.amazon.eventstream' });
      res.write(frame1);
      await delay(400);
      res.end(frame2);
    };
    const token = gateway.mint('agent-b', bedrockRoute());
    const answer = await call(gateway.endpoint, `/model/${SENT}/converse-stream`, {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(answer.status).toBe(200);
    expect(answer.headers['content-type']).toBe('application/vnd.amazon.eventstream');
    expect(answer.bytes.equals(Buffer.concat([frame1, frame2]))).toBe(true);
    expect(answer.firstChunkAt).toBeLessThan(300);
  });
});

describe('Bedrock’s Mantle API on a Bedrock API key', () => {
  const KEY = 'ABSK-REAL-BEDROCK-KEY-OF-AGENT';
  const MANTLE = 'https://bedrock-mantle.eu-west-1.api.aws';
  function mantleRoute(region = 'eu-west-1', upstream = MANTLE): GatewayRoute {
    return { ...bareKey('bedrock-mantle', KEY, upstream), bedrock: { region } };
  }

  it('forwards Qwen’s Anthropic-shaped call to the login’s own region with the key as a bearer token', async () => {
    expect(upstreamFor('bedrock-mantle', { region: 'eu-west-1' })).toBe(MANTLE);
    const token = gateway.mint('agent-q', mantleRoute());
    const answer = await call(gateway.endpoint, '/anthropic/v1/messages?beta=true', {
      headers: {
        authorization: `Bearer ${token}`,
        'anthropic-version': '2023-06-01',
        'anthropic-beta': 'interleaved-thinking-2025-05-14',
        'x-app': 'cli',
        'x-stainless-lang': 'js',
        'x-api-key': 'other',
        'openai-project': 'other',
      },
    });
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${MANTLE}/anthropic/v1/messages`]);
    const seen = upstream.seen[0]!;
    expect(seen.headers).toMatchObject({
      authorization: `Bearer ${KEY}`,
      'anthropic-version': '2023-06-01',
      'anthropic-beta': 'interleaved-thinking-2025-05-14',
      'x-app': 'cli',
      'x-stainless-lang': 'js',
    });
    expect(seen.headers['x-api-key']).toBeUndefined();
    expect(seen.headers['openai-project']).toBeUndefined();
  });

  it('refuses every other path or method', async () => {
    const token = gateway.mint('agent-q', mantleRoute());
    const headers = { authorization: `Bearer ${token}` };
    for (const [method, path] of [
      ['GET', '/anthropic/v1/messages'],
      ['POST', '/anthropic/v1/messages/batches'],
      ['POST', '/anthropic/v1/files'],
      ['POST', '/v1/responses'],
      ['POST', '/v1/chat/completions'],
      ['GET', '/v1/models'],
      ['POST', '/openai/v1/responses'],
      ['POST', `/model/anthropic.claude-v2%3A1/invoke`],
    ] as const)
      expect(
        (
          await call(gateway.endpoint, path, {
            method,
            ...(method === 'GET' ? { body: '' } : {}),
            headers,
          })
        ).status,
        `${method} ${path}`
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });

  it('holds a login to a region where Mantle runs, on that region’s host', () => {
    for (const region of ['eu-central-2', 'us-west-1', 'us-gov-west-1', 'evil.example#'])
      expect(
        () =>
          gateway.mint('agent-q', mantleRoute(region, `https://bedrock-mantle.${region}.api.aws`)),
        region
      ).toThrow('not a region where Bedrock Mantle runs');
    expect(() =>
      gateway.mint('agent-q', mantleRoute('eu-west-1', 'https://bedrock-mantle.eu-north-1.api.aws'))
    ).toThrow('only to its own API host');
    expect(() =>
      gateway.mint(
        'agent-q',
        mantleRoute('eu-west-1', 'https://bedrock-runtime.eu-west-1.amazonaws.com')
      )
    ).toThrow('only to its own API host');
    expect(() => gateway.mint('agent-q', { ...mantleRoute(), bedrock: undefined })).toThrow(
      'needs its region'
    );
  });

  it('streams an SSE answer through unchanged, as it comes', async () => {
    upstream.respond = async (res) => {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.write('event: message_start\ndata: {}\n\n');
      await delay(400);
      res.end('event: message_stop\ndata: {}\n\n');
    };
    const token = gateway.mint('agent-q', mantleRoute());
    const answer = await call(gateway.endpoint, '/anthropic/v1/messages', {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(answer.body).toBe('event: message_start\ndata: {}\n\nevent: message_stop\ndata: {}\n\n');
    expect(answer.firstChunkAt).toBeLessThan(300);
  });
});

describe('Anthropic for Goose, Qwen, Junie and Hermes', () => {
  it('sends Hermes’s Messages call, made under `/anthropic`, to Anthropic’s own path', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const answer = await call(gateway.endpoint, '/anthropic/v1/messages', {
      headers: { 'x-api-key': token, 'anthropic-version': '2023-06-01' },
    });
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${ANTHROPIC}/v1/messages`]);
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
    for (const path of ['/anthropic/v1/models', '/anthropic/models', '/anthropic/api/v1/models'])
      expect(
        (await call(gateway.endpoint, path, { ...GET, headers: { 'x-api-key': token } })).status,
        path
      ).toBe(403);
  });

  it('forwards Goose’s model listing', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const answer = await call(gateway.endpoint, '/v1/models', {
      ...GET,
      headers: { 'x-api-key': token, 'anthropic-version': '2023-06-01' },
    });
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${ANTHROPIC}/v1/models`]);
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
  });

  it('takes the token as a bearer token and still sends the key as x-api-key', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const answer = await call(gateway.endpoint, '/v1/messages', {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(answer.status).toBe(200);
    const seen = upstream.seen[0]!;
    expect(seen.headers['x-api-key']).toBe(REAL_A);
    expect(seen.headers.authorization).toBeUndefined();
    expect(JSON.stringify(seen)).not.toContain(GATEWAY_TOKEN_PREFIX);
  });
});

describe('OpenRouter’s Anthropic-shaped API', () => {
  const KEY = 'sk-or-REAL-KEY-OF-AGENT';

  it.each([
    ['/api/v1/messages?beta=true', 'x-api-key'],
    ['/api/v1/v1/messages?beta=true', 'x-api-key'],
    ['/api/v1/messages', 'authorization'],
  ] as const)(
    'forwards %s (token in %s) to /api/v1/messages with the key as a bearer token',
    async (path, tokenIn) => {
      const token = gateway.mint('agent-r', bareKey('openrouter', KEY));
      const answer = await call(gateway.endpoint, path, {
        headers: {
          [tokenIn]: tokenIn === 'authorization' ? `Bearer ${token}` : token,
          'anthropic-version': '2023-06-01',
          'anthropic-beta': 'fine-grained-tool-streaming-2025-05-14',
          'x-openrouter-categories': 'cli-agent',
        },
      });
      expect(answer.status).toBe(200);
      const query = path.includes('?') ? '?beta=true' : '';
      expect(chosen.map(String)).toEqual([`https://openrouter.ai/api/v1/messages${query}`]);
      const seen = upstream.seen[0]!;
      expect(seen.headers).toMatchObject({
        authorization: `Bearer ${KEY}`,
        'anthropic-version': '2023-06-01',
        'anthropic-beta': 'fine-grained-tool-streaming-2025-05-14',
        'x-openrouter-categories': 'cli-agent',
      });
      expect(seen.headers['x-api-key']).toBeUndefined();
    }
  );

  it('refuses the rest of the Anthropic API there', async () => {
    const token = gateway.mint('agent-r', bareKey('openrouter', KEY));
    for (const path of [
      '/api/v1/messages/count_tokens',
      '/api/v1/v1/messages/batches',
      '/api/v1/v1/chat/completions',
      '/api/messages',
      '/v1/messages',
    ])
      expect(
        (await call(gateway.endpoint, path, { headers: { 'x-api-key': token } })).status,
        path
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });
});

describe('Gemini on Vertex AI as Pi calls it', () => {
  const REGIONAL = 'https://europe-west1-aiplatform.googleapis.com';

  it.each(['generateContent', 'streamGenerateContent'])(
    'sends %s with no project or region on to the login’s own',
    async (method) => {
      const token = gateway.mint('agent-p', {
        ...vertexRoute(),
        upstream: REGIONAL,
        vertex: { project: 'p1', region: 'europe-west1' },
      });
      const answer = await call(
        gateway.endpoint,
        `/v1/publishers/google/models/gemini-2.5-pro:${method}?alt=sse&key=x`,
        { headers: { 'x-goog-api-key': token } }
      );
      expect(answer.status).toBe(200);
      expect(chosen.map(String)).toEqual([
        `${REGIONAL}/v1/projects/p1/locations/europe-west1/publishers/google/models/gemini-2.5-pro:${method}?alt=sse`,
      ]);
      const seen = upstream.seen[0]!;
      expect(seen.headers.authorization).toBe('Bearer fake-google-access-token');
      expect(seen.headers['x-goog-api-key']).toBeUndefined();
    }
  );

  it('uses the global host for a global login, and refuses what else Pi’s path could name', async () => {
    const token = gateway.mint('agent-p', vertexRoute());
    const headers = { 'x-goog-api-key': token };
    expect(
      (
        await call(
          gateway.endpoint,
          '/v1/publishers/google/models/gemini-2.5-pro:generateContent',
          { headers }
        )
      ).status
    ).toBe(200);
    expect(chosen.map(String)).toEqual([
      `${VERTEX_GLOBAL}/v1/projects/p1/locations/global/publishers/google/models/gemini-2.5-pro:generateContent`,
    ]);
    for (const path of [
      '/v1/publishers/google/models/gemini-2.5-pro:countTokens',
      '/v1/publishers/google/models/gemini-2.5-pro:predict',
      '/v1beta1/publishers/google/models/gemini-2.5-pro:generateContent',
      '/v1/publishers/anthropic/models/claude:rawPredict',
      '/v1/publishers/google/models/a/b:generateContent',
      '/v1/publishers/google/models/..:generateContent',
    ])
      expect((await call(gateway.endpoint, path, { headers })).status, path).toBe(403);
    expect(upstream.seen).toHaveLength(1);
  });
});

describe('Gemini on Vertex AI as Antigravity calls it', () => {
  const STREAM = '/v1beta/models/gemini-4-carbon:streamGenerateContent';
  const AT_GLOBAL = `${VERTEX_GLOBAL}/v1/projects/p1/locations/global/publishers/google/models/gemini-4-carbon`;

  it('sends agy’s Gemini API calls to the login’s own project at global, and nowhere else', async () => {
    const token = gateway.mint('agent-g', vertexRoute());
    const headers = {
      authorization: `Bearer ${token}`,
      'x-goog-api-client': 'genai-go/1.36.0',
      'x-goog-user-project': 'someone-elses-project',
      'x-goog-api-key': 'AIza-a-key-of-the-agents-choosing',
    };
    for (const path of [
      `${STREAM}?alt=sse&key=x`,
      '/v1beta/models/gemini-4-carbon:generateContent',
    ])
      expect((await call(gateway.endpoint, path, { headers })).status, path).toBe(200);
    expect(chosen.map(String)).toEqual([
      `${AT_GLOBAL}:streamGenerateContent?alt=sse`,
      `${AT_GLOBAL}:generateContent`,
    ]);
    for (const seen of upstream.seen) {
      expect(seen.headers.authorization).toBe('Bearer fake-google-access-token');
      expect(seen.headers['x-goog-api-client']).toBe('genai-go/1.36.0');
      expect(seen.headers['x-goog-user-project']).toBeUndefined();
      expect(seen.headers['x-goog-api-key']).toBeUndefined();
    }
    for (const path of [
      '/v1beta/models/gemini-4-carbon:countTokens',
      '/v1beta/models/gemini-4-carbon:embedContent',
      '/v1beta/models/a/b:generateContent',
      '/v1beta/models/..:generateContent',
      '/v1beta/tunedModels/t1:generateContent',
      '/v1/models/gemini-4-carbon:generateContent',
    ])
      expect((await call(gateway.endpoint, path, { headers })).status, path).toBe(403);
    expect(upstream.seen).toHaveLength(2);
  });

  it('sends a regional login’s calls to its own region’s host and path', async () => {
    const regional = 'https://europe-west1-aiplatform.googleapis.com';
    const token = gateway.mint('agent-g', {
      ...vertexRoute(),
      upstream: regional,
      vertex: { project: 'p2', region: 'europe-west1' },
    });
    const answer = await call(gateway.endpoint, `${STREAM}?alt=sse`, {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(answer.status).toBe(200);
    expect(chosen.map(String)).toEqual([
      `${regional}/v1/projects/p2/locations/europe-west1/publishers/google/models/gemini-4-carbon:streamGenerateContent?alt=sse`,
    ]);
  });

  describe('a streamed answer slow to start', () => {
    // Wide enough apart that a slow CI machine can't blur a keepalive into the answer.
    const WAIT_MS = 400;
    const EVERY_MS = 100;
    /** When a provider answers that is kept alive first: well after the first keepalive. */
    const LATE_MS = WAIT_MS + 150;
    const EVENT = 'data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}\n\n';
    let kept: ProviderGateway;
    let token: string;

    beforeEach(async () => {
      kept = makeGateway({
        limits: {
          sseKeepaliveAfterMs: WAIT_MS,
          sseKeepaliveEveryMs: EVERY_MS,
          idleTimeoutMs: 2_000,
        },
      });
      await kept.start();
      kept.setReady();
      token = kept.mint('agent-g', vertexRoute());
    });

    afterEach(async () => {
      await kept.close();
    });

    const stream = (path = `${STREAM}?alt=sse`, headers: Record<string, string> = {}) =>
      call(kept.endpoint, path, { headers: { authorization: `Bearer ${token}`, ...headers } });
    const answerAfter =
      (ms: number, status: number, body: string, headers: Record<string, string> = {}) =>
      async (res: ServerResponse) => {
        await delay(ms);
        res.writeHead(status, { 'content-type': 'text/event-stream', ...headers });
        res.end(body);
      };

    it('keeps the provider’s own answer, a 429 included, when it starts in time', async () => {
      const error =
        '{"error":{"code":429,"message":"Resource exhausted.","status":"RESOURCE_EXHAUSTED"}}';
      upstream.respond = answerAfter(10, 429, error, { 'content-type': 'application/json' });
      const answer = await stream();
      expect(answer.status).toBe(429);
      expect(answer.body).toBe(error);
      upstream.respond = answerAfter(10, 200, EVENT);
      const fast = await stream();
      expect(fast.status).toBe(200);
      expect(fast.body).toBe(EVENT);
    });

    it('is answered at once and kept alive, its events following', async () => {
      const answersAt = WAIT_MS + 5 * EVERY_MS;
      upstream.respond = answerAfter(answersAt, 200, EVENT);
      const answer = await stream();
      expect(answer.status).toBe(200);
      expect(answer.headers['content-type']).toBe('text/event-stream');
      expect(answer.firstChunkAt).toBeLessThan(answersAt - 2 * EVERY_MS);
      expect(answer.body.endsWith(EVENT)).toBe(true);
      const meanwhile = answer.body.slice(0, -EVENT.length);
      expect(meanwhile.replaceAll(': keepalive\n\n', '')).toBe('');
      expect(meanwhile.split(': keepalive\n\n').length - 1).toBeGreaterThanOrEqual(2);
      expect(upstream.seen[0]!.headers['accept-encoding']).toBe('identity');
    });

    it('counts the wait from when the call came, not from when the credential was had', async () => {
      const credentialTakes = WAIT_MS - 50;
      token = kept.mint('agent-g', {
        ...vertexRoute(),
        credential: async () => {
          await delay(credentialTakes);
          return { header: 'authorization', value: 'Bearer fake-google-access-token' };
        },
      });
      upstream.respond = answerAfter(600, 200, EVENT);
      const answer = await stream();
      expect(answer.status).toBe(200);
      // Kept alive from WAIT_MS after the call came; counted from the credential, it would be
      // WAIT_MS later than that. Half way between the two leaves room either side.
      expect(answer.firstChunkAt).toBeLessThan(WAIT_MS + credentialTakes / 2);
      expect(answer.body.endsWith(EVENT)).toBe(true);
    });

    it('ends with the provider’s error as one last event', async () => {
      const said = { code: 429, message: 'Resource exhausted.', status: 'RESOURCE_EXHAUSTED' };
      for (const body of [JSON.stringify({ error: said }), JSON.stringify([{ error: said }])]) {
        upstream.respond = answerAfter(LATE_MS, 429, body, {
          'content-type': 'application/json',
        });
        const answer = await stream();
        expect(answer.status).toBe(200);
        expect(answer.body.startsWith(': keepalive\n\n')).toBe(true);
        expect(answer.body.endsWith(`data: ${JSON.stringify({ error: said })}\n\n`)).toBe(true);
      }
      upstream.respond = answerAfter(LATE_MS, 503, '<html>unavailable</html>');
      const unworded = await stream();
      expect(
        unworded.body.endsWith(
          'data: {"error":{"code":503,"message":"The provider answered 503."}}\n\n'
        )
      ).toBe(true);
    });

    it('ends with an error event when the provider never answers', async () => {
      upstream.respond = () => {};
      const answer = await stream();
      expect(answer.status).toBe(200);
      expect(
        answer.body.endsWith(
          'data: {"error":{"code":502,"message":"The agents controller could not reach the provider."}}\n\n'
        )
      ).toBe(true);
      expect(log.lines.some((line) => line.includes('"reason":"upstream_failed"'))).toBe(true);
    });

    it('asks for an answer that isn’t compressed, so one sent after the headers is plain', async () => {
      upstream.respond = async (res) => {
        await delay(LATE_MS);
        const wanted = upstream.seen.at(-1)!.headers['accept-encoding'] ?? '';
        if (wanted.includes('gzip')) {
          res.writeHead(200, { 'content-type': 'text/event-stream', 'content-encoding': 'gzip' });
          res.end(gzipSync(EVENT));
        } else {
          res.writeHead(200, { 'content-type': 'text/event-stream' });
          res.end(EVENT);
        }
      };
      const answer = await stream(`${STREAM}?alt=sse`, { 'accept-encoding': 'gzip, deflate' });
      expect(answer.body.endsWith(EVENT)).toBe(true);
    });

    it('ends with an error event for a success that isn’t a plain event stream', async () => {
      upstream.respond = answerAfter(LATE_MS, 200, '[{"candidates":[]}]', {
        'content-type': 'application/json',
      });
      const answer = await stream();
      expect(answer.status).toBe(200);
      expect(answer.body.startsWith(': keepalive\n\n')).toBe(true);
      expect(answer.body).not.toContain('candidates');
      expect(
        answer.body.endsWith(
          'data: {"error":{"code":502,"message":"The provider answered with something other than an event stream, which the gateway does not pass on here."}}\n\n'
        )
      ).toBe(true);
      upstream.respond = answerAfter(LATE_MS, 200, 'compressed', {
        'content-encoding': 'gzip',
      });
      expect(
        (await stream()).body.endsWith(
          'data: {"error":{"code":502,"message":"The provider answered in an encoding the gateway does not pass on."}}\n\n'
        )
      ).toBe(true);
      // Each is the gateway's own refusal: counted, and logged with why, not as a 200 served.
      expect(kept.counts().refused).toBe(2);
      const refusals = log.lines.filter((line) => line.includes('refused a call'));
      expect(refusals.some((line) => line.includes('"reason":"upstream_not_event_stream"'))).toBe(
        true
      );
      expect(refusals.some((line) => line.includes('"reason":"upstream_encoding"'))).toBe(true);
      expect(refusals.every((line) => line.includes('"status":502'))).toBe(true);
      upstream.respond = answerAfter(LATE_MS, 200, EVENT, {
        'content-type': 'text/event-stream; charset=utf-8',
      });
      expect((await stream()).body.endsWith(EVENT)).toBe(true);
      expect(kept.counts().refused).toBe(2);
    });

    it('stops when the agent goes away, ending the call upstream', async () => {
      let upstreamClosed = false;
      upstream.respond = (res) => {
        res.on('close', () => {
          upstreamClosed = true;
        });
      };
      await new Promise<void>((resolve, reject) => {
        const req = request(`${kept.endpoint}${STREAM}?alt=sse`, {
          method: 'POST',
          headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
          agent: false,
        });
        req.on('response', (res) => {
          res.once('data', () => {
            req.destroy();
            resolve();
          });
        });
        req.on('error', (error) => {
          if (!req.destroyed) reject(error);
        });
        req.end('{}');
      });
      for (let i = 0; i < 40 && !upstreamClosed; i += 1) await delay(25);
      expect(upstreamClosed).toBe(true);
    });

    it('keeps agy’s stream alive on a Gemini API key too, with the key in x-goog-api-key', async () => {
      const gemini = kept.mint('agent-k', bareKey('gemini', 'AIza-REAL-KEY'));
      const answersAt = WAIT_MS + 5 * EVERY_MS;
      upstream.respond = answerAfter(answersAt, 200, EVENT);
      const answer = await call(kept.endpoint, `${STREAM}?alt=sse`, {
        headers: { authorization: `Bearer ${gemini}`, 'x-goog-api-client': 'genai-go/1.36.0' },
      });
      expect(answer.status).toBe(200);
      expect(answer.firstChunkAt).toBeLessThan(answersAt - 2 * EVERY_MS);
      expect(answer.body.startsWith(': keepalive\n\n')).toBe(true);
      expect(answer.body.endsWith(EVENT)).toBe(true);
      const seen = upstream.seen.at(-1)!;
      expect(seen.path).toBe(`${STREAM}?alt=sse`);
      expect(seen.headers['x-goog-api-key']).toBe('AIza-REAL-KEY');
      expect(seen.headers.authorization).toBeUndefined();
      expect(seen.headers['accept-encoding']).toBe('identity');
      // Not a call that isn't streamed.
      upstream.respond = answerAfter(WAIT_MS + 60, 200, EVENT);
      const plain = await call(kept.endpoint, '/v1beta/models/gemini-4-carbon:generateContent', {
        headers: { authorization: `Bearer ${gemini}` },
      });
      expect(plain.firstChunkAt).toBeGreaterThanOrEqual(WAIT_MS + 40);
    });

    it('never holds open Claude’s calls, a call that isn’t streamed, or a stream not in SSE', async () => {
      for (const path of [
        '/v1/projects/p1/locations/global/publishers/anthropic/models/claude-x:streamRawPredict',
        '/v1beta/models/gemini-4-carbon:generateContent',
        STREAM,
      ]) {
        upstream.respond = answerAfter(WAIT_MS + 60, 200, EVENT);
        const answer = await stream(path);
        expect(answer.body, path).toBe(EVENT);
        expect(answer.firstChunkAt, path).toBeGreaterThanOrEqual(WAIT_MS + 40);
      }
    });
  });
});

describe('a token in the base URL', () => {
  it('serves a CLI that sends no credential (Vertex with its own auth skipped), stripping the token', async () => {
    const token = gateway.mint('agent-v', vertexRoute());
    const base = baseUrlWithToken(gateway.endpoint, token);
    const path =
      '/v1/projects/p1/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    const res = await call(base, path);
    expect(res.status).toBe(200);
    expect(upstream.seen[0]!.path).toBe(path);
    expect(upstream.seen[0]!.headers.authorization).toBe('Bearer fake-google-access-token');
    expect(JSON.stringify(upstream.seen[0])).not.toContain(GATEWAY_TOKEN_PREFIX);
  });

  it('refuses a withdrawn or made-up token in the base URL', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    gateway.forget('agent-a');
    expect((await call(baseUrlWithToken(gateway.endpoint, token), '/v1/messages')).status).toBe(
      401
    );
    expect(
      (
        await call(
          baseUrlWithToken(gateway.endpoint, `${GATEWAY_TOKEN_PREFIX}${'x'.repeat(30)}`),
          '/v1/messages'
        )
      ).status
    ).toBe(401);
    expect(upstream.seen).toHaveLength(0);
  });
});

describe('what it refuses', () => {
  it('only forwards the routes the provider’s CLI needs', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const headers = { 'x-api-key': token };
    expect((await call(gateway.endpoint, '/v1/files', { headers })).status).toBe(403);
    expect((await call(gateway.endpoint, '/v1/messages', { method: 'GET', headers })).status).toBe(
      403
    );
    expect((await call(gateway.endpoint, '/v1/messages%2f..%2fadmin', { headers })).status).toBe(
      403
    );
    expect((await call(gateway.endpoint, '/v1/messages/count_tokens', { headers })).status).toBe(
      200
    );
    expect(upstream.seen.map((s) => s.path)).toEqual(['/v1/messages/count_tokens']);
  });

  it('holds a Vertex login to its own project and region', async () => {
    const token = gateway.mint('agent-v', vertexRoute());
    const headers = { authorization: `Bearer ${token}` };
    const own =
      '/v1/projects/p1/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    const other =
      '/v1/projects/p2/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    expect((await call(gateway.endpoint, own, { headers })).status).toBe(200);
    expect((await call(gateway.endpoint, other, { headers })).status).toBe(403);
    expect(upstream.seen).toHaveLength(1);
    expect(upstream.seen[0]!.headers.authorization).toBe('Bearer fake-google-access-token');
  });

  it('refuses a body larger than the limit, without calling the provider', async () => {
    const small = makeGateway({ limits: { maxBodyBytes: 64 } });
    await small.start();
    small.setReady();
    try {
      const token = small.mint('agent-a', anthropicKey(REAL_A));
      const res = await call(small.endpoint, '/v1/messages', {
        headers: { 'x-api-key': token },
        body: JSON.stringify({ pad: 'x'.repeat(200) }),
      });
      expect(res.status).toBe(413);
      expect(upstream.seen).toHaveLength(0);
    } finally {
      await small.close();
    }
  });

  it('limits one agent’s calls in flight, and not another agent’s', async () => {
    const tight = makeGateway({ limits: { maxConcurrentPerAgent: 1 } });
    await tight.start();
    tight.setReady();
    const waiting: (() => void)[] = [];
    const releaseAll = () => {
      for (const go of waiting.splice(0)) go();
    };
    upstream.respond = async (res) => {
      await new Promise<void>((r) => waiting.push(r));
      res.writeHead(200);
      res.end('{}');
    };
    try {
      const tokenA = tight.mint('agent-a', anthropicKey(REAL_A));
      const tokenB = tight.mint('agent-b', anthropicKey(REAL_B));
      const first = call(tight.endpoint, '/v1/messages', { headers: { 'x-api-key': tokenA } });
      await delay(100);
      const second = await call(tight.endpoint, '/v1/messages', {
        headers: { 'x-api-key': tokenA },
      });
      expect(second.status).toBe(429);
      expect(second.headers['retry-after']).toBe('1');
      const other = call(tight.endpoint, '/v1/messages', { headers: { 'x-api-key': tokenB } });
      await delay(100);
      // agent-b got through while agent-a was at its limit.
      expect(waiting).toHaveLength(2);
      releaseAll();
      expect((await first).status).toBe(200);
      expect((await other).status).toBe(200);
    } finally {
      await tight.close();
    }
  });

  it('limits one agent’s calls per minute', async () => {
    let clock = 1_000_000;
    const counted = makeGateway({ limits: { maxPerMinutePerAgent: 2 }, now: () => clock });
    await counted.start();
    counted.setReady();
    try {
      const token = counted.mint('agent-a', anthropicKey(REAL_A));
      const headers = { 'x-api-key': token };
      expect((await call(counted.endpoint, '/v1/messages', { headers })).status).toBe(200);
      expect((await call(counted.endpoint, '/v1/messages', { headers })).status).toBe(200);
      expect((await call(counted.endpoint, '/v1/messages', { headers })).status).toBe(429);
      clock += 61_000;
      expect((await call(counted.endpoint, '/v1/messages', { headers })).status).toBe(200);
    } finally {
      await counted.close();
    }
  });

  it('says the provider is unreachable rather than hanging', async () => {
    const nowhere = makeGateway({ send: standInSend(() => 'http://127.0.0.1:1') });
    await nowhere.start();
    nowhere.setReady();
    try {
      const token = nowhere.mint('agent-a', anthropicKey(REAL_A));
      const res = await call(nowhere.endpoint, '/v1/messages', {
        headers: { 'x-api-key': token },
      });
      expect(res.status).toBe(502);
      expect(res.body).toContain('could not reach the provider');
    } finally {
      await nowhere.close();
    }
  });

  it('fronts a route only to its provider’s own https host', () => {
    const anthropicTo = (upstream: string): GatewayRoute => ({ ...anthropicKey(REAL_A), upstream });
    for (const upstream of [
      'http://api.anthropic.com',
      'https://api.anthropic.com/',
      'https://api.anthropic.com:8443',
      'https://user@api.anthropic.com',
      'https://api.anthropic.com.attacker.example',
      'https://api.anthropic.com/v1',
      OPENAI,
    ])
      expect(() => gateway.mint('agent-a', anthropicTo(upstream)), upstream).toThrow(
        'only to its own API host'
      );
    expect(() => gateway.mint('agent-o', { ...openaiKey('k'), upstream: ANTHROPIC })).toThrow();
    // Vertex: the host of the login's own region, and the global host for global.
    const regional = { project: 'p1', region: 'us-east5' };
    expect(() =>
      gateway.mint('agent-v', { ...vertexRoute(), vertex: regional, upstream: VERTEX_GLOBAL })
    ).toThrow();
    expect(() =>
      gateway.mint('agent-v', {
        ...vertexRoute(),
        vertex: regional,
        upstream: 'https://europe-west1-aiplatform.googleapis.com',
      })
    ).toThrow();
    expect(() =>
      gateway.mint('agent-v', {
        ...vertexRoute(),
        vertex: { project: 'p1', region: 'evil' },
        upstream: 'https://evil-aiplatform.googleapis.com',
      })
    ).toThrow();
    expect(() => gateway.mint('agent-v', { ...vertexRoute(), vertex: undefined })).toThrow();
    expect(
      gateway
        .mint('agent-v', {
          ...vertexRoute(),
          vertex: regional,
          upstream: 'https://us-east5-aiplatform.googleapis.com',
        })
        .startsWith(GATEWAY_TOKEN_PREFIX)
    ).toBe(true);
    expect(gateway.has('agent-a')).toBe(false);
  });

  it('refuses a bad upstream in update and register too, keeping what the agent had', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    const bad = { ...anthropicKey('sk-ant-api03-OTHER'), upstream: 'https://attacker.example' };
    expect(() => gateway.update('agent-a', bad)).toThrow();
    expect(() =>
      gateway.register('agent-b', `${GATEWAY_TOKEN_PREFIX}${'b'.repeat(43)}`, bad)
    ).toThrow();
    expect(gateway.has('agent-b')).toBe(false);
    await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
    expect(chosen[0]!.origin).toBe(ANTHROPIC);
  });

  it('says so when the credential can’t be had, and logs a fixed reason, never the error', async () => {
    const token = gateway.mint('agent-a', {
      provider: 'anthropic',
      upstream: ANTHROPIC,
      credential: async () => {
        throw new Error('token exchange failed for ya29.LEAKED-IN-AN-ERROR');
      },
    });
    const res = await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(res.status).toBe(502);
    expect(upstream.seen).toHaveLength(0);
    const all = log.lines.join('\n');
    expect(all).toContain('"reason":"credential_unavailable"');
    expect(all).not.toContain('LEAKED');
    expect(all).not.toContain('token exchange failed');
  });
});

describe('a login its provider refused', () => {
  const failing = (error: Error) =>
    gateway.mint('agent-a', {
      provider: 'anthropic',
      upstream: ANTHROPIC,
      credential: async () => {
        throw error;
      },
    });

  it.each([
    ['Google refused the token exchange', new TokenRefused(400)],
    ['Google said the login is not authorised', new TokenRefused(401)],
    ['OpenAI refused the renewal', new ChatgptRefreshRefused(400)],
  ])(
    'is said as a refused sign-in (%s), so the agent’s login is checked again',
    async (_, error) => {
      const res = await call(gateway.endpoint, '/v1/messages', {
        headers: { 'x-api-key': failing(error) },
      });
      expect(res.status).toBe(401);
      expect(res.body).toContain('credential refused');
      expect(upstream.seen).toHaveLength(0);
      expect(log.lines.join('\n')).toContain('"reason":"credential_refused"');
    }
  );

  it.each([
    ['Google unreachable', new TokenUnreachable()],
    ['Google failing', new TokenRefused(503)],
    ['Google rate-limiting', new TokenRefused(429)],
    ['OpenAI unreachable', new ChatgptRefreshUnreachable()],
  ])('is not taken for a refusal when the provider just didn’t answer (%s)', async (_, error) => {
    const res = await call(gateway.endpoint, '/v1/messages', {
      headers: { 'x-api-key': failing(error) },
    });
    expect(res.status).toBe(502);
    expect(log.lines.join('\n')).toContain('"reason":"credential_unavailable"');
  });
});

describe('its counts', () => {
  it('counts the agents it fronts and the calls it refused', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    gateway.mint('agent-b', anthropicBearer(REAL_B));
    expect(gateway.counts()).toEqual({ agents: 2, refused: 0 });
    await call(gateway.endpoint, '/v1/files', { headers: { 'x-api-key': token } });
    await call(gateway.endpoint, '/v1/messages');
    gateway.forget('agent-b');
    expect(gateway.counts()).toEqual({ agents: 1, refused: 2 });
  });
});

describe('what it logs', () => {
  it('never logs a credential, an opaque token or a body', async () => {
    const token = gateway.mint('agent-a', anthropicKey(REAL_A));
    await call(gateway.endpoint, '/v1/messages', {
      headers: { 'x-api-key': token },
      body: '{"messages":[{"content":"SECRET-PROMPT-TEXT"}]}',
    });
    await call(gateway.endpoint, '/v1/files', { headers: { 'x-api-key': token } });
    await call(gateway.endpoint, '/v1/messages', {
      headers: { 'x-api-key': `${GATEWAY_TOKEN_PREFIX}wrong` },
    });
    const all = log.lines.join('\n');
    expect(all).not.toContain(REAL_A);
    expect(all).not.toContain(token);
    expect(all).not.toContain(GATEWAY_TOKEN_PREFIX);
    expect(all).not.toContain('SECRET-PROMPT-TEXT');
    expect(all).toContain('"reason":"route"');
  });

  it('never logs a path carrying a token, whether the call is served or refused', async () => {
    const token = gateway.mint('agent-v', vertexRoute());
    const base = baseUrlWithToken(gateway.endpoint, token);
    const own =
      '/v1/projects/p1/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    const other =
      '/v1/projects/p2/locations/global/publishers/anthropic/models/claude:streamRawPredict';
    expect((await call(base, own)).status).toBe(200);
    expect((await call(base, other)).status).toBe(403);
    expect((await call(base, '/v1/files')).status).toBe(403);
    const made = `${GATEWAY_TOKEN_PREFIX}${'z'.repeat(40)}`;
    expect((await call(baseUrlWithToken(gateway.endpoint, made), own)).status).toBe(401);
    upstream.respond = (res) => {
      res.destroy();
    };
    expect((await call(base, own)).status).toBe(502);
    expect(log.lines.length).toBeGreaterThan(3);
    const all = log.lines.join('\n');
    expect(all).not.toContain(token);
    expect(all).not.toContain(made);
    expect(all).not.toContain(GATEWAY_TOKEN_PREFIX);
    expect(all).not.toContain('/t/');
    expect(all).not.toContain('/v1/projects');
  });

  it('says a repeated refusal once a minute, with a count', async () => {
    let clock = 5_000_000;
    const quiet = makeGateway({ now: () => clock });
    await quiet.start();
    quiet.setReady();
    try {
      const token = quiet.mint('agent-a', anthropicKey(REAL_A));
      for (let i = 0; i < 3; i++)
        await call(quiet.endpoint, '/v1/files', { headers: { 'x-api-key': token } });
      clock += 61_000;
      await call(quiet.endpoint, '/v1/files', { headers: { 'x-api-key': token } });
      const refusals = log.lines.filter((l) => l.startsWith('The provider gateway refused a call'));
      expect(refusals).toHaveLength(2);
      expect(refusals[1]).toContain('"sinceLastSaid":2');
    } finally {
      await quiet.close();
    }
  });
});

describe('a probe token', () => {
  it('works for a few calls, then is used up', async () => {
    const token = gateway.mintProbe('p1', anthropicKey(REAL_A));
    const headers = { 'x-api-key': token };
    for (let i = 0; i < PROBE_MAX_CALLS; i++)
      expect((await call(gateway.endpoint, '/v1/messages', { headers })).status).toBe(200);
    const after = await call(gateway.endpoint, '/v1/messages', { headers });
    expect(after.status).toBe(401);
    expect(after.body).toContain('expired or been used up');
    expect(upstream.seen).toHaveLength(PROBE_MAX_CALLS);
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
  });

  it('a refused route doesn’t spend a call, and other providers’ routes stay shut', async () => {
    const token = gateway.mintProbe('p1', anthropicKey(REAL_A));
    const headers = { 'x-api-key': token };
    expect((await call(gateway.endpoint, '/v1/files', { headers })).status).toBe(403);
    expect((await call(gateway.endpoint, '/v1/responses', { headers })).status).toBe(403);
    for (let i = 0; i < PROBE_MAX_CALLS; i++)
      expect((await call(gateway.endpoint, '/v1/messages', { headers })).status).toBe(200);
  });

  it('stops after two minutes, whether or not it was used', async () => {
    let clock = 9_000_000;
    const timed = makeGateway({ now: () => clock });
    await timed.start();
    timed.setReady();
    try {
      const used = timed.mintProbe('p1', anthropicKey(REAL_A));
      timed.mintProbe('p2', anthropicKey(REAL_A));
      const headers = { 'x-api-key': used };
      expect((await call(timed.endpoint, '/v1/messages', { headers })).status).toBe(200);
      clock += PROBE_LIFETIME_MS - 1;
      expect((await call(timed.endpoint, '/v1/messages', { headers })).status).toBe(200);
      expect(timed.probes()).toBe(2);
      clock += 1;
      expect((await call(timed.endpoint, '/v1/messages', { headers })).status).toBe(401);
      // The unused one went too, without a call or a forget.
      expect(timed.probes()).toBe(0);
      expect(log.lines.join('\n')).toContain('"reason":"probe_expired"');
    } finally {
      await timed.close();
    }
  });

  it('stops at once when the probe ends', async () => {
    const token = gateway.mintProbe('p1', anthropicKey(REAL_A));
    gateway.forgetProbe('p1');
    expect(
      (await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } })).status
    ).toBe(401);
    expect(upstream.seen).toHaveLength(0);
  });

  it('is never renewed, registered again or counted as an agent', async () => {
    const token = gateway.mintProbe('p1', anthropicKey(REAL_A));
    expect(gateway.update('probe:p1', anthropicKey(REAL_B))).toBe(false);
    expect(() => gateway.register('probe:p1', token, anthropicKey(REAL_A))).toThrow();
    expect(() => gateway.mint('probe:p1', anthropicKey(REAL_A))).toThrow();
    expect(() => gateway.mintProbe('p1', anthropicKey(REAL_A))).toThrow();
    expect(() => gateway.mintProbe('bad id/..', anthropicKey(REAL_A))).toThrow();
    expect(() =>
      gateway.mintProbe('p2', { ...anthropicKey(REAL_A), upstream: 'https://attacker.example' })
    ).toThrow();
    gateway.mint('agent-a', anthropicKey(REAL_A));
    expect(gateway.counts().agents).toBe(1);
    expect(gateway.probes()).toBe(1);
    await call(gateway.endpoint, '/v1/messages', { headers: { 'x-api-key': token } });
    expect(upstream.seen[0]!.headers['x-api-key']).toBe(REAL_A);
    expect(log.lines.join('\n')).not.toContain(token);
  });
});

describe('Meta Muse Code API', () => {
  const KEY = 'LLM-REAL-MUSE-KEY-OF-AGENT';
  const META = 'https://api.meta.ai';

  it('forwards Muse’s responses, catalog and search calls with the key as a bearer token', async () => {
    expect(upstreamFor('muse')).toBe(META);
    const token = gateway.mint('agent-m', bareKey('muse', KEY, META));
    const resp = await call(gateway.endpoint, '/v1/responses?extra=dropped', {
      headers: {
        authorization: `Bearer ${token}`,
        'x-client-id': 'tbh:serve',
        'x-meta-ai-gateway-session-id': 'sess-1',
        'x-tbh-session-id': 'sess-1',
        'x-tbh-thread-id': 'thread-1',
        'x-tbh-agent-role': 'main',
        traceparent: '00-01900000000070008000000000000002-67a9d13e1df2ff6a-01',
        'x-api-key': 'other',
        cookie: 'secret=1',
      },
    });
    expect(resp.status).toBe(200);
    expect(chosen.map(String)).toEqual([`${META}/v1/responses`]);
    const seen = upstream.seen[0]!;
    expect(seen.headers).toMatchObject({
      authorization: `Bearer ${KEY}`,
      'x-client-id': 'tbh:serve',
      'x-meta-ai-gateway-session-id': 'sess-1',
      'x-tbh-session-id': 'sess-1',
      'x-tbh-thread-id': 'thread-1',
      'x-tbh-agent-role': 'main',
      traceparent: '00-01900000000070008000000000000002-67a9d13e1df2ff6a-01',
    });
    expect(seen.headers['x-api-key']).toBeUndefined();
    expect(seen.headers.cookie).toBeUndefined();

    const models = await call(gateway.endpoint, '/muse-code/models', {
      method: 'GET',
      body: '',
      headers: { authorization: `Bearer ${token}`, 'x-client-id': 'tbh:serve' },
    });
    expect(models.status).toBe(200);
    expect(chosen[1]?.toString()).toBe(`${META}/muse-code/models`);
  });

  it('forwards the config and page-open calls Muse 1.4.28 makes on its API origin', async () => {
    const token = gateway.mint('agent-m', bareKey('muse', KEY, META));
    const headers = { authorization: `Bearer ${token}`, 'x-client-id': 'tbh:serve' };
    const config = await call(gateway.endpoint, '/muse-code/config', {
      method: 'GET',
      body: '',
      headers,
    });
    expect(config.status).toBe(200);
    const open = await call(gateway.endpoint, '/muse-code/browser_open', {
      body: JSON.stringify({ url: 'https://example.com/' }),
      headers,
    });
    expect(open.status).toBe(200);
    expect(chosen.map(String)).toEqual([
      `${META}/muse-code/config`,
      `${META}/muse-code/browser_open`,
    ]);
    for (const seen of upstream.seen) expect(seen.headers.authorization).toBe(`Bearer ${KEY}`);
  });

  it('refuses every other path or method', async () => {
    const token = gateway.mint('agent-m', bareKey('muse', KEY, META));
    const headers = { authorization: `Bearer ${token}` };
    for (const [method, path] of [
      ['GET', '/v1/responses'],
      ['POST', '/muse-code/models'],
      ['POST', '/muse-code/feedback'],
      ['POST', '/muse-code/telemetry/traces'],
      ['POST', '/muse-code/config'],
      ['GET', '/muse-code/config/other'],
      ['GET', '/muse-code/browser_open'],
      ['POST', '/v1/files'],
      ['POST', '/v1/messages'],
    ] as const)
      expect(
        (
          await call(gateway.endpoint, path, {
            method,
            ...(method === 'GET' ? { body: '' } : {}),
            headers,
          })
        ).status,
        `${method} ${path}`
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });
});

describe('DeepSeek’s API for DeepSeek Harness', () => {
  const KEY = 'sk-REAL-DEEPSEEK-KEY-OF-AGENT';
  const DEEPSEEK = 'https://api.deepseek.com';

  it('forwards its Messages and Files calls with the key in x-api-key, and its web tools with it as a bearer token', async () => {
    expect(upstreamFor('deepseek')).toBe(DEEPSEEK);
    const token = gateway.mint('agent-d', bareKey('deepseek', KEY, DEEPSEEK));
    const turn = await call(gateway.endpoint, '/anthropic/v1/messages', {
      headers: {
        'x-api-key': token,
        'anthropic-version': '2023-06-01',
        'anthropic-beta': 'files-api-2025-04-14',
        'x-deepseek-harness-session-id': 'session-1',
        'x-deepseek-harness-user-id': 'user-1',
        'x-deepseek-harness-compact': '1',
        authorization: 'Bearer other',
      },
    });
    expect(turn.status).toBe(200);
    expect(upstream.seen[0]!.headers).toMatchObject({
      'x-api-key': KEY,
      'anthropic-version': '2023-06-01',
      'anthropic-beta': 'files-api-2025-04-14',
      'x-deepseek-harness-session-id': 'session-1',
      'x-deepseek-harness-user-id': 'user-1',
      'x-deepseek-harness-compact': '1',
    });
    expect(upstream.seen[0]!.headers.authorization).toBeUndefined();
    const headers = { 'x-api-key': token };
    expect((await call(gateway.endpoint, '/anthropic/v1/files', { headers })).status).toBe(200);
    expect(
      (
        await call(gateway.endpoint, '/anthropic/v1/files?limit=100&after_id=file_1&purpose=x', {
          ...GET,
          headers,
        })
      ).status
    ).toBe(200);
    expect(
      (await call(gateway.endpoint, '/anthropic/v1/files/file_1', { ...GET, headers })).status
    ).toBe(200);
    expect(
      (
        await call(gateway.endpoint, '/anthropic/v1/files/file_1', {
          method: 'DELETE',
          body: '',
          headers,
        })
      ).status
    ).toBe(200);
    const search = await call(gateway.endpoint, '/v1/tools/search', {
      headers: { authorization: `Bearer ${token}` },
    });
    expect(search.status).toBe(200);
    expect(chosen.map(String)).toEqual([
      `${DEEPSEEK}/anthropic/v1/messages`,
      `${DEEPSEEK}/anthropic/v1/files`,
      `${DEEPSEEK}/anthropic/v1/files?limit=100&after_id=file_1`,
      `${DEEPSEEK}/anthropic/v1/files/file_1`,
      `${DEEPSEEK}/anthropic/v1/files/file_1`,
      `${DEEPSEEK}/v1/tools/search`,
    ]);
    expect(upstream.seen.at(-1)!.headers.authorization).toBe(`Bearer ${KEY}`);
    expect(upstream.seen.at(-1)!.headers['x-api-key']).toBeUndefined();
  });

  it('refuses every other path or method', async () => {
    const token = gateway.mint('agent-d', bareKey('deepseek', KEY, DEEPSEEK));
    const headers = { 'x-api-key': token };
    for (const [method, path] of [
      ['POST', '/v1/messages'],
      ['POST', '/chat/completions'],
      ['POST', '/v1/chat/completions'],
      ['GET', '/anthropic/v1/models'],
      ['POST', '/anthropic/v1/messages/count_tokens'],
      ['GET', '/anthropic/v1/files/file_1/content'],
      ['PUT', '/anthropic/v1/files/file_1'],
      ['GET', '/v1/tools/search'],
      ['POST', '/v1/tools/other'],
      ['GET', '/user/balance'],
    ] as const)
      expect(
        (
          await call(gateway.endpoint, path, {
            method,
            ...(method === 'GET' ? { body: '' } : {}),
            headers,
          })
        ).status,
        `${method} ${path}`
      ).toBe(403);
    expect(upstream.seen).toEqual([]);
  });
});
