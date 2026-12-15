import type * as http from 'node:http';
import { createServer, request, type IncomingMessage, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, expect, it, vi } from 'vitest';
import {
  followsProxySettings,
  reachesGoogleThroughProxy,
  startModelCatalogRelay,
  type ModelCatalogRelay,
} from './model-catalog-relay';

/** Every HTTP server created, the relay's included, so a test can reach the relay's own. */
const created = vi.hoisted(() => [] as http.Server[]);
vi.mock('node:http', async (original) => {
  const actual = await original<typeof http>();
  return {
    ...actual,
    createServer: (...args: Parameters<typeof actual.createServer>) => {
      const server = actual.createServer(...args);
      created.push(server);
      return server;
    },
  };
});

interface Seen {
  method: string;
  url: string;
  headers: IncomingMessage['headers'];
  body: string;
}

/** Google, as far as the relay can tell: answers each call with `answer`, recording what it was sent. */
async function fakeGoogle(
  answer: (seen: Seen) => { status: number; headers?: Record<string, string>; body: string }
): Promise<{ url: string; seen: Seen[]; server: Server }> {
  const seen: Seen[] = [];
  const server = createServer(async (request, response) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(chunk as Buffer);
    const call = {
      method: request.method ?? '',
      url: request.url ?? '',
      headers: request.headers,
      body: Buffer.concat(chunks).toString('utf8'),
    };
    seen.push(call);
    const { status, headers, body } = answer(call);
    response.writeHead(status, { 'content-type': 'application/json', ...headers });
    response.end(body);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  servers.push(server);
  return { url: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, seen, server };
}

const servers: Server[] = [];
const relays: ModelCatalogRelay[] = [];
afterEach(async () => {
  created.length = 0;
  await Promise.all(relays.splice(0).map((relay) => relay.close().catch(() => {})));
  await Promise.all(
    servers.splice(0).map(
      (server) =>
        new Promise<void>((resolve) => {
          server.close(() => resolve());
          server.closeAllConnections();
        })
    )
  );
});

async function relayTo(upstream: string, env: Record<string, string> = {}) {
  const refused: number[] = [];
  const errors: Error[] = [];
  const relay = await startModelCatalogRelay({
    upstream,
    env,
    onRefused: () => refused.push(1),
    onError: (error) => errors.push(error),
  });
  relays.push(relay);
  return { relay, refused, errors };
}

/** Sends `target` to the relay as the request line's target, exactly as written. */
function sendTarget(relayUrl: string, target: string): Promise<number> {
  const { hostname, port } = new URL(relayUrl);
  return new Promise((resolve, reject) => {
    request({ hostname, port, path: target }, (answer) => {
      answer.resume();
      answer.on('end', () => resolve(answer.statusCode ?? 0));
    })
      .on('error', reject)
      .end();
  });
}

/** Resolves when `emitter` emits `event`. */
const once = (emitter: NodeJS.EventEmitter, event: string) =>
  new Promise<void>((resolve) => emitter.once(event, () => resolve()));

const CATALOG = '/v1beta:fetchDefaultConfig?vertexLocation=projects%2Fp%2Flocations%2Fglobal';

/** Google's refusal of an account that may not use the project it bills the call to. */
const USER_PROJECT_DENIED = JSON.stringify({
  error: {
    code: 403,
    status: 'PERMISSION_DENIED',
    message: 'Caller does not have required permission to use project p.',
    details: [
      {
        '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
        reason: 'USER_PROJECT_DENIED',
        domain: 'googleapis.com',
        metadata: { service: 'businessaicode.googleapis.com', consumer: 'projects/p' },
      },
      { '@type': 'type.googleapis.com/google.rpc.LocalizedMessage', locale: 'en-US', message: '…' },
      { '@type': 'type.googleapis.com/google.rpc.Help', links: [] },
    ],
  },
});

it('passes a call through to Google unchanged, and Google’s answer back', async () => {
  const google = await fakeGoogle(() => ({
    status: 200,
    headers: { 'x-answer': 'kept' },
    body: '{"models":["a"]}',
  }));
  const { relay, refused } = await relayTo(google.url);
  const answer = await fetch(
    `${relay.url}/v1beta/projects/p/locations/global:fetchExperiences?x=1`,
    {
      method: 'POST',
      headers: { authorization: 'Bearer token', 'x-goog-user-project': 'p' },
      body: '{"ask":true}',
    }
  );
  expect(answer.status).toBe(200);
  expect(answer.headers.get('x-answer')).toBe('kept');
  expect(await answer.text()).toBe('{"models":["a"]}');
  expect(google.seen).toEqual([
    expect.objectContaining({
      method: 'POST',
      url: '/v1beta/projects/p/locations/global:fetchExperiences?x=1',
      body: '{"ask":true}',
      headers: expect.objectContaining({
        authorization: 'Bearer token',
        'x-goog-user-project': 'p',
        host: google.url.slice('http://'.length),
      }),
    }),
  ]);
  expect(refused).toEqual([]);
});

it('passes the catalog through when Google gives it', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '{"config":{}}' }));
  const { relay, refused } = await relayTo(google.url);
  const answer = await fetch(`${relay.url}${CATALOG}`, { headers: { 'accept-encoding': 'gzip' } });
  expect(answer.status).toBe(200);
  expect(await answer.text()).toBe('{"config":{}}');
  expect(google.seen[0]?.url).toBe(CATALOG);
  expect(google.seen[0]?.headers['accept-encoding']).toBeUndefined();
  expect(refused).toEqual([]);
});

it('answers Google’s refusal to bill the catalog to the project as the service turned off, saying so once', async () => {
  const google = await fakeGoogle(() => ({ status: 403, body: USER_PROJECT_DENIED }));
  const { relay, refused } = await relayTo(google.url);
  for (let call = 0; call < 2; call++) {
    const answer = await fetch(`${relay.url}${CATALOG}`);
    expect(answer.status).toBe(403);
    expect(await answer.json()).toMatchObject({
      error: {
        code: 403,
        status: 'PERMISSION_DENIED',
        details: [
          {
            '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
            reason: 'SERVICE_DISABLED',
            metadata: { service: 'businessaicode.googleapis.com' },
          },
        ],
      },
    });
  }
  expect(google.seen).toHaveLength(2);
  expect(refused).toEqual([1]);
});

it('leaves every other refusal as Google said it', async () => {
  const otherReason = USER_PROJECT_DENIED.replace('USER_PROJECT_DENIED', 'IAM_PERMISSION_DENIED');
  const google = await fakeGoogle((seen) => ({
    status: 403,
    body: seen.url.startsWith('/v1beta:fetchDefaultConfig') ? otherReason : USER_PROJECT_DENIED,
  }));
  const { relay, refused } = await relayTo(google.url);
  const catalog = await fetch(`${relay.url}${CATALOG}`);
  expect(catalog.status).toBe(403);
  expect(await catalog.text()).toBe(otherReason);
  const other = await fetch(`${relay.url}/v1beta/projects/p/locations/global:fetchAdminControls`);
  expect(other.status).toBe(403);
  expect(await other.text()).toBe(USER_PROJECT_DENIED);
  expect(refused).toEqual([]);
});

it('leaves a refusal it cannot read as Google said it', async () => {
  const google = await fakeGoogle(() => ({ status: 403, body: 'Forbidden' }));
  const { relay } = await relayTo(google.url);
  const answer = await fetch(`${relay.url}${CATALOG}`);
  expect(answer.status).toBe(403);
  expect(await answer.text()).toBe('Forbidden');
});

it('answers 502, naming Google, when Google cannot be reached', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '' }));
  await new Promise<void>((resolve) => google.server.close(() => resolve()));
  servers.splice(servers.indexOf(google.server), 1);
  const { relay } = await relayTo(google.url);
  const answer = await fetch(`${relay.url}${CATALOG}`);
  expect(answer.status).toBe(502);
  expect(await answer.text()).toContain(`Switch could not reach ${google.url}`);
});

it('stops listening when closed, even with a connection still open', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '{}' }));
  const { relay } = await relayTo(google.url);
  expect((await fetch(`${relay.url}${CATALOG}`, { keepalive: true })).status).toBe(200);
  await relay.close();
  await expect(fetch(`${relay.url}${CATALOG}`)).rejects.toThrow();
});

it('sends every call to Google’s host, whatever form agy’s request target takes', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '{}' }));
  const { relay } = await relayTo(google.url);
  for (const target of [`//elsewhere.invalid${CATALOG}`, `http://elsewhere.invalid${CATALOG}`])
    expect(await sendTarget(relay.url, target)).toBe(200);
  expect(google.seen.map((call) => [call.url, call.headers.host])).toEqual([
    [CATALOG, google.url.slice('http://'.length)],
    [CATALOG, google.url.slice('http://'.length)],
  ]);
});

it('ends the call to Google when agy abandons its request part way', async () => {
  let arrived!: (incoming: IncomingMessage) => void;
  const googleCall = new Promise<IncomingMessage>((resolve) => (arrived = resolve));
  const google = createServer((incoming) => arrived(incoming));
  await new Promise<void>((resolve) => google.listen(0, '127.0.0.1', resolve));
  servers.push(google);
  const { relay } = await relayTo(`http://127.0.0.1:${(google.address() as AddressInfo).port}`);
  const { hostname, port } = new URL(relay.url);
  const upload = request({ hostname, port, method: 'POST', path: CATALOG });
  upload.on('error', () => {});
  upload.write('part of a body');
  const call = await googleCall;
  const ended = once(call, 'close');
  upload.destroy();
  await ended;
  expect(call.complete).toBe(false);
});

it('ends the call to Google when agy hangs up while Google is answering', async () => {
  let answering!: (response: http.ServerResponse) => void;
  const googleAnswer = new Promise<http.ServerResponse>((resolve) => (answering = resolve));
  const google = createServer((_incoming, response) => {
    response.writeHead(200, { 'content-type': 'text/event-stream' });
    response.write('data: first\n\n');
    answering(response);
  });
  await new Promise<void>((resolve) => google.listen(0, '127.0.0.1', resolve));
  servers.push(google);
  const { relay } = await relayTo(`http://127.0.0.1:${(google.address() as AddressInfo).port}`);
  const abort = new AbortController();
  const answer = await fetch(`${relay.url}/v1beta:streamSomething`, { signal: abort.signal });
  await answer.body!.getReader().read();
  const response = await googleAnswer;
  const ended = once(response, 'close');
  abort.abort();
  await ended;
  expect(response.writableFinished).toBe(false);
});

it('cuts agy off, rather than leave it waiting, when Google drops a call part way through its answer', async () => {
  const google = createServer((_incoming, response) => {
    response.writeHead(200, { 'content-type': 'application/json' });
    response.write('{"partial":');
    setImmediate(() => response.socket?.destroy());
  });
  await new Promise<void>((resolve) => google.listen(0, '127.0.0.1', resolve));
  servers.push(google);
  const { relay } = await relayTo(`http://127.0.0.1:${(google.address() as AddressInfo).port}`);
  const answer = await fetch(`${relay.url}/v1beta/projects/p/locations/global:fetchExperiences`);
  await expect(answer.text()).rejects.toThrow();
});

it('answers 502 when Google drops a refusal of the catalog part way through', async () => {
  const google = createServer((_incoming, response) => {
    response.writeHead(403, { 'content-type': 'application/json' });
    response.write('{"error":');
    setImmediate(() => response.socket?.destroy());
  });
  await new Promise<void>((resolve) => google.listen(0, '127.0.0.1', resolve));
  servers.push(google);
  const { relay, refused } = await relayTo(
    `http://127.0.0.1:${(google.address() as AddressInfo).port}`
  );
  const answer = await fetch(`${relay.url}${CATALOG}`);
  expect(answer.status).toBe(502);
  expect(refused).toEqual([]);
});

it('reports a failure of its own after it started, rather than take the host down', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '{}' }));
  const { relay, errors } = await relayTo(google.url);
  const failure = Object.assign(new Error('accept EMFILE'), { code: 'EMFILE' });
  created.at(-1)!.emit('error', failure);
  expect(errors).toEqual([failure]);
  expect((await fetch(`${relay.url}${CATALOG}`)).status).toBe(200);
});

it('can be closed more than once', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '{}' }));
  const { relay } = await relayTo(google.url);
  await Promise.all([relay.close(), relay.close()]);
  await expect(relay.close()).resolves.toBeUndefined();
});

it('answers a request target it cannot read with 400, and keeps serving', async () => {
  const google = await fakeGoogle(() => ({ status: 200, body: '{}' }));
  const { relay, errors } = await relayTo(google.url);
  for (const target of ['//:80/foo', 'http://[bad/'])
    expect(await sendTarget(relay.url, target)).toBe(400);
  expect((await fetch(`${relay.url}${CATALOG}`)).status).toBe(200);
  expect(google.seen.map((call) => call.url)).toEqual([CATALOG]);
  expect(errors).toEqual([]);
});

it('reaches Google through the proxy agy is set to use', async () => {
  const proxied: string[] = [];
  const proxy = createServer((incoming, response) => {
    proxied.push(incoming.url ?? '');
    incoming.resume();
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end('{"through":"proxy"}');
  });
  await new Promise<void>((resolve) => proxy.listen(0, '127.0.0.1', resolve));
  servers.push(proxy);
  const proxyUrl = `http://127.0.0.1:${(proxy.address() as AddressInfo).port}`;
  const { relay } = await relayTo('http://google.invalid', {
    HTTP_PROXY: proxyUrl,
    ALL_PROXY: 'http://ignored.invalid:1',
  });
  const answer = await fetch(`${relay.url}${CATALOG}`);
  expect(await answer.text()).toBe('{"through":"proxy"}');
  expect(proxied).toEqual([`http://google.invalid${CATALOG}`]);
});

it('knows which Node versions send a call through the proxy an agent is given', () => {
  for (const version of ['22.21.0', '22.22.1', '24.5.0', '24.19.0', '26.14.0'])
    expect(followsProxySettings(version)).toBe(true);
  for (const version of ['22.13.0', '22.20.0', '23.11.0', '24.4.1'])
    expect(followsProxySettings(version)).toBe(false);
});

it('takes agy to go through a proxy only when one is set for HTTPS, as Go reads it', () => {
  expect(reachesGoogleThroughProxy({ HTTPS_PROXY: 'http://proxy.test:3128' })).toBe(true);
  expect(reachesGoogleThroughProxy({ https_proxy: 'http://proxy.test:3128' })).toBe(true);
  expect(reachesGoogleThroughProxy({ HTTP_PROXY: 'http://proxy.test:3128' })).toBe(false);
  expect(reachesGoogleThroughProxy({ ALL_PROXY: 'http://proxy.test:3128' })).toBe(false);
  expect(reachesGoogleThroughProxy({})).toBe(false);
});
