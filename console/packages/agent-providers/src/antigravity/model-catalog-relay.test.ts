import { createServer, type IncomingMessage, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, expect, it } from 'vitest';
import { startModelCatalogRelay, type ModelCatalogRelay } from './model-catalog-relay';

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

async function relayTo(upstream: string) {
  const refused: number[] = [];
  const relay = await startModelCatalogRelay({ upstream, onRefused: () => refused.push(1) });
  relays.push(relay);
  return { relay, refused };
}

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
