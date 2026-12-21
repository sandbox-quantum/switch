import { once } from 'node:events';
import type { AddressInfo } from 'node:net';
import {
  parseRelayAuthorization,
  RELAY_TOKEN_PREFIX,
  relayKey,
  relayProof,
} from '@sandboxaq/switch-agent-runtime';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { type WebSocket, WebSocketServer } from 'ws';
import { SEALED_LOGIN_ALG, type SealedLogin } from '../sealed-login';
import type { SecretScope } from '../sealed-secret';
import { openHubStream, SECRET_TIMEOUT_MS } from './hub-stream';

const TOKEN = `${RELAY_TOKEN_PREFIX}example-relay-token`;
const quiet = { debug: () => {}, info: () => {}, warn: () => {}, error: () => {} };
const GRANT: { scope: SecretScope; sealed: SealedLogin } = {
  scope: {
    controllerId: 'controller-1',
    agentId: 'agent-1',
    secretId: 'secret-1',
    name: 'EXAMPLE_API_KEY',
    delivery: 'env',
    expiresAt: null,
  },
  sealed: {
    alg: SEALED_LOGIN_ALG,
    key_id: 'example-key',
    ephemeral_key: 'AAAA',
    nonce: 'AAAA',
    ciphertext: 'AAAA',
  },
};

type Ask = { type: 'open_secret'; id: number; scope: unknown; sealed: unknown };

/** A hub that proves itself as the relay, says connected on hello, and answers each ask with `answer`. */
async function fakeHub(answer: (ask: Ask, socket: WebSocket) => void) {
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  await once(server, 'listening');
  const asks: Ask[] = [];
  server.on('connection', (socket, req) => {
    const signed = parseRelayAuthorization(req.headers.authorization ?? '')!;
    socket.send(
      JSON.stringify({ type: 'relay_proof', proof: relayProof(relayKey(TOKEN), signed.nonce) })
    );
    socket.on('message', (raw) => {
      const message = JSON.parse(String(raw)) as { type: string };
      if (message.type === 'hello') socket.send(JSON.stringify({ type: 'connected' }));
      if (message.type === 'open_secret') {
        asks.push(message as Ask);
        answer(message as Ask, socket);
      }
    });
  });
  const { port } = server.address() as AddressInfo;
  return { server, asks, url: `ws://127.0.0.1:${port}/hub` };
}

const cleanups: (() => void)[] = [];
afterEach(() => {
  vi.useRealTimers();
  for (const cleanup of cleanups.splice(0)) cleanup();
});

async function connect(hub: Awaited<ReturnType<typeof fakeHub>>) {
  const stop = new AbortController();
  let connected!: () => void;
  const ready = new Promise<void>((resolve) => (connected = resolve));
  const openStream = openHubStream(hub.url, undefined, { controllerId: 'controller-1' });
  openStream({
    creds: { agentId: 'agent-1', apiEndpoint: '', token: TOKEN },
    connectionId: 'host-connection',
    scope: 'all',
    filter: 'addressed',
    rooms: [],
    onEvent: async () => {},
    onGap: async () => {},
    onEvicted: () => {},
    onConnected: () => connected(),
    log: quiet,
    signal: stop.signal,
  }).start();
  cleanups.push(() => {
    stop.abort();
    for (const client of hub.server.clients) client.terminate();
    hub.server.close();
  });
  await ready;
  return openStream.openSecret!;
}

describe('opening a secret over the hub', () => {
  it('has no opener unless the controller named itself', async () => {
    const hub = await fakeHub(() => {});
    cleanups.push(() => hub.server.close());
    expect(openHubStream(hub.url).openSecret).toBeUndefined();
    expect(
      openHubStream(hub.url, undefined, { controllerId: 'controller-1' }).openSecret?.controllerId
    ).toBe('controller-1');
  });

  it('asks with the scope and sealed value, and resolves with the value the hub sends', async () => {
    const hub = await fakeHub((ask, socket) =>
      socket.send(JSON.stringify({ type: 'secret', id: ask.id, value: 'example-secret-value' }))
    );
    const openSecret = await connect(hub);
    expect(await openSecret(GRANT)).toBe('example-secret-value');
    expect(hub.asks).toEqual([{ type: 'open_secret', id: expect.any(Number), ...GRANT }]);
  });

  it('rejects with the reason the hub gives', async () => {
    const hub = await fakeHub((ask, socket) =>
      socket.send(JSON.stringify({ type: 'secret', id: ask.id, error: 'it was granted elsewhere' }))
    );
    const openSecret = await connect(hub);
    await expect(openSecret(GRANT)).rejects.toThrow('it was granted elsewhere');
  });

  it('rejects when the hub closes before answering', async () => {
    const hub = await fakeHub((_, socket) => socket.close(1012, 'restarting'));
    const openSecret = await connect(hub);
    await expect(openSecret(GRANT)).rejects.toThrow(/hub closed before it opened it/);
  });

  it('rejects when the hub does not answer in time', async () => {
    const hub = await fakeHub(() => {});
    const openSecret = await connect(hub);
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const opening = openSecret(GRANT);
    const rejected = expect(opening).rejects.toThrow(/did not open it within 10 s/);
    await vi.waitFor(() => expect(hub.asks).toHaveLength(1), { interval: 1 });
    vi.advanceTimersByTime(SECRET_TIMEOUT_MS);
    await rejected;
  });

  it('rejects at once when the hub is not open or not connected', async () => {
    const hub = await fakeHub(() => {});
    cleanups.push(() => hub.server.close());
    const unopened = openHubStream(hub.url, undefined, { controllerId: 'controller-1' });
    await expect(unopened.openSecret!(GRANT)).rejects.toThrow(/not open yet/);
    const openSecret = await connect(hub);
    for (const client of hub.server.clients) client.terminate();
    await vi.waitFor(() => expect(openSecret(GRANT)).rejects.toThrow(/hub is not connected/));
    expect(hub.asks).toEqual([]);
  });

  it('refuses a server that sends null before proof, and drops null frames after proof without crashing', async () => {
    const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
    await once(server, 'listening');
    cleanups.push(() => {
      for (const client of server.clients) client.terminate();
      server.close();
    });
    let attempt = 0;
    server.on('connection', (socket, req) => {
      attempt++;
      if (attempt === 1) {
        socket.send('null');
        return;
      }
      const signed = parseRelayAuthorization(req.headers.authorization ?? '')!;
      socket.send(
        JSON.stringify({ type: 'relay_proof', proof: relayProof(relayKey(TOKEN), signed.nonce) })
      );
      socket.on('message', (raw) => {
        const message = JSON.parse(String(raw)) as { type: string; id?: number };
        if (message.type === 'hello') {
          socket.send('null');
          socket.send(JSON.stringify({ type: 'connected' }));
        }
        if (message.type === 'open_secret') {
          socket.send('null');
          socket.send(JSON.stringify({ type: 'secret', id: message.id, value: 'after-null' }));
        }
      });
    });
    const { port } = server.address() as AddressInfo;
    const errors: string[] = [];
    const stop = new AbortController();
    cleanups.push(() => stop.abort());
    let connected!: () => void;
    const ready = new Promise<void>((resolve) => (connected = resolve));
    const openStream = openHubStream(`ws://127.0.0.1:${port}/hub`, undefined, {
      controllerId: 'controller-1',
    });
    openStream({
      creds: { agentId: 'agent-1', apiEndpoint: '', token: TOKEN },
      connectionId: 'host-connection',
      scope: 'all',
      filter: 'addressed',
      rooms: [],
      onEvent: async () => {},
      onGap: async () => {},
      onEvicted: () => {},
      onConnected: () => connected(),
      log: { ...quiet, error: (msg: string) => void errors.push(msg) },
      signal: stop.signal,
    }).start();
    await ready;
    expect(await openStream.openSecret!(GRANT)).toBe('after-null');
    expect(errors).toEqual(
      expect.arrayContaining([
        expect.stringMatching(/first message that is not JSON/),
        'Dropped a message from the agent controller hub that is not JSON',
      ])
    );
  });
});
