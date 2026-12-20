import { setTimeout as delay } from 'node:timers/promises';
import {
  generateSealingKeyPair,
  HUB_CLOSE,
  HUB_PROTOCOL,
  openAgentSecret,
  type SealedLogin,
  sealAgentSecret,
  type SecretScope,
} from '@switch-console/agent-providers';
import { afterEach, describe, expect, it } from 'vitest';
import WebSocket from 'ws';
import { AgentHub } from './agent-hub';
import { AccessTokens } from './api';
import { HostTickets } from './host-tickets';
import { HubSocket, type HubValve, type HubValveLink } from './hub-socket';
import { silentLogger } from './log';
import { LocalRelay } from './relay';
import { UpstreamForwarder } from './relay-forward';
import { FakeCore } from './testing/fake-core';
import { hubAuthorization } from './testing/hub-authorization';

/**
 * The hub socket with box mode off (desktop and self-installed machines: as before) and on (the
 * frame cap, and the valve's frames kept off the hub's own messages). The
 * real box valve is tested in `box/hub-valve.test.ts`; here a stand-in is enough.
 */

let core: FakeCore;
let relay: LocalRelay;

async function start(
  options: Omit<ConstructorParameters<typeof HubSocket>[0], 'hub' | 'log'> = {}
): Promise<void> {
  core = new FakeCore();
  await core.start();
  const hub = new AgentHub({
    log: silentLogger,
    bufferLimit: 100,
    onCursor: () => {},
    onChange: () => {},
  });
  const tokens = new AccessTokens({
    fetch,
    server: core.url,
    controllerId: core.controllerId,
    credential: async () => core.credential,
    now: Date.now,
    log: silentLogger,
  });
  relay = new LocalRelay({
    log: silentLogger,
    roomFor: (agentId, sessionId) => hub.roomFor(agentId, sessionId),
    runsOutdatedHost: async () => false,
    now: () => Date.now(),
    hub: new HubSocket({ hub, log: silentLogger, ...options }),
    forwarder: new UpstreamForwarder({
      server: core.url,
      auth: { token: () => tokens.get(), invalidate: () => {}, revoked: () => {} },
      log: silentLogger,
    }),
  });
  await relay.start(null);
  hub.streamAttached();
  hub.attach('agent-1', 0, ['room-a']);
  relay.setReady();
}

async function connect(): Promise<WebSocket> {
  const socket = new WebSocket(relay.hubUrl, {
    headers: { Authorization: hubAuthorization(relay, 'agent-1') },
  });
  await new Promise((resolve) => socket.once('open', resolve));
  return socket;
}

const closeCode = (socket: WebSocket) =>
  new Promise<number>((resolve) => socket.once('close', (code) => resolve(code)));

const hello = JSON.stringify({
  type: 'hello',
  protocol: HUB_PROTOCOL,
  startCursor: null,
  placements: {},
});
const bigValveFrame = JSON.stringify({
  type: 'valve',
  op: 'state',
  pad: 'x'.repeat(2 * 1024 * 1024),
});

/** A stand-in for the box valve: says which frames are its own and records who joined. */
function standInValve(proven: boolean) {
  const joined: string[] = [];
  const received: string[] = [];
  const valve: HubValve = {
    valve: { enabled: true },
    ready: Promise.resolve(),
    trusted: async () => proven,
    share: () => 1,
    isFrame: (raw) => raw.startsWith('{"type":"valve"'),
    join: ({ agentId }): HubValveLink => {
      joined.push(agentId);
      return { receive: (raw) => void received.push(raw), close: () => {} };
    },
  };
  return { valve, joined, received };
}

afterEach(async () => {
  await relay.close();
  await core.stop();
});

describe('the hub socket with box mode off', () => {
  it('sets no frame cap: a 2 MiB frame is read, and refused as unreadable rather than too big', async () => {
    await start();
    const socket = await connect();
    const closed = closeCode(socket);
    socket.send(bigValveFrame);
    expect(await closed).toBe(HUB_CLOSE.refused);
  });

  it('reads a valve-shaped frame as a hub message, and closes the connection over it', async () => {
    await start({ box: false });
    const socket = await connect();
    const closed = closeCode(socket);
    socket.send(hello);
    socket.send(JSON.stringify({ type: 'valve', op: 'admit', requestId: 1 }));
    expect(await closed).toBe(HUB_CLOSE.refused);
  });
});

describe('the hub socket with box mode on', () => {
  it('closes a connection that sends a frame over 1 MiB, before buffering it all', async () => {
    await start({ box: true });
    const socket = await connect();
    const closed = closeCode(socket);
    socket.send(bigValveFrame);
    expect(await closed).toBe(1009);
  });

  it('a proven host joins the valve, and its valve frames go to the valve', async () => {
    const stand = standInValve(true);
    await start({ box: true, valve: stand.valve });
    const socket = await connect();
    socket.send(hello);
    for (let tries = 0; !stand.joined.length && tries < 100; tries++) await delay(10);
    expect(stand.joined).toEqual(['agent-1']);
    const frame = JSON.stringify({ type: 'valve', op: 'admit', requestId: 1 });
    socket.send(frame);
    for (let tries = 0; !stand.received.length && tries < 100; tries++) await delay(10);
    expect(stand.received).toEqual([frame]);
    expect(socket.readyState).toBe(WebSocket.OPEN);
    socket.close();
  });

  it('drops the valve frames of an unproven host, and keeps its hub connection', async () => {
    const stand = standInValve(false);
    await start({ box: true, valve: stand.valve });
    const socket = await connect();
    socket.send(hello);
    socket.send(JSON.stringify({ type: 'valve', op: 'admit', requestId: 1 }));
    await delay(100);
    expect(stand.joined).toEqual([]);
    expect(stand.received).toEqual([]);
    expect(socket.readyState).toBe(WebSocket.OPEN);
    socket.close();
  });
});

describe('opening a secret on the hub', () => {
  const keys = generateSealingKeyPair();
  const SCOPE: SecretScope = {
    controllerId: 'controller-1',
    agentId: 'agent-1',
    secretId: 'secret-1',
    name: 'EXAMPLE_API_KEY',
    delivery: 'env',
    expiresAt: null,
  };
  const VALUE = 'example-secret-value';
  const ask = (id: number, scope: unknown = SCOPE, sealed?: unknown) =>
    JSON.stringify({
      type: 'open_secret',
      id,
      scope,
      sealed:
        sealed ??
        sealAgentSecret({ publicKey: keys.publicKey, scope: scope as SecretScope, value: VALUE }),
    });
  /** The controller's opener: bound to its own id and to the agent the hub names. */
  const asked: string[] = [];
  const openSecret = async (
    agentId: string,
    grant: { scope: SecretScope; sealed: SealedLogin }
  ) => {
    asked.push(agentId);
    return openAgentSecret({
      keys,
      expected: { controllerId: 'controller-1', agentId },
      ...grant,
      now: new Date(),
    });
  };
  const answer = (socket: WebSocket, id: number) =>
    new Promise<{ type: string; id: number; value?: string; error?: string }>((resolve) => {
      const on = (raw: WebSocket.RawData) => {
        const message = JSON.parse(String(raw)) as { type: string; id: number };
        if (message.type === 'secret' && message.id === id) {
          socket.off('message', on);
          resolve(message);
        }
      };
      socket.on('message', on);
    });

  afterEach(() => {
    asked.length = 0;
  });

  it("opens the agent's own grant, and refuses another agent's or another controller's, keeping the socket open", async () => {
    await start({ openSecret });
    const socket = await connect();
    socket.send(hello);
    const own = answer(socket, 1);
    socket.send(ask(1));
    expect(await own).toEqual({ type: 'secret', id: 1, value: VALUE });
    const otherAgent = answer(socket, 2);
    socket.send(ask(2, { ...SCOPE, agentId: 'agent-2' }));
    expect((await otherAgent).error).toMatch(/another agent \(agent-2\)/);
    const otherController = answer(socket, 3);
    socket.send(ask(3, { ...SCOPE, controllerId: 'controller-other' }));
    expect((await otherController).error).toMatch(/another machine \(controller-other\)/);
    // Opened for the agent the signed upgrade names, whatever the scope says.
    expect(asked).toEqual(['agent-1', 'agent-1', 'agent-1']);
    expect(socket.readyState).toBe(WebSocket.OPEN);
    socket.close();
  });

  it('closes a socket that asks before its hello, opening nothing', async () => {
    await start({ openSecret });
    const socket = await connect();
    const closed = closeCode(socket);
    socket.send(ask(1));
    expect(await closed).toBe(HUB_CLOSE.refused);
    expect(asked).toEqual([]);
  });

  it('answers an error, and keeps the socket open, with no opener or a malformed ask', async () => {
    await start();
    const bare = await connect();
    bare.send(hello);
    const none = answer(bare, 1);
    bare.send(ask(1));
    expect((await none).error).toBe('this agent controller opens no secrets');
    expect(bare.readyState).toBe(WebSocket.OPEN);
    bare.close();
    await relay.close();
    await core.stop();

    await start({ openSecret });
    const socket = await connect();
    socket.send(hello);
    const badScope = answer(socket, 1);
    socket.send(ask(1, { ...SCOPE, delivery: 'pigeon' }, { alg: 'none' }));
    expect((await badScope).error).toBe('the secret it was asked to open is malformed');
    const badSealed = answer(socket, 2);
    socket.send(ask(2, SCOPE, { alg: 'none' }));
    expect((await badSealed).error).toBe('the secret it was asked to open is malformed');
    expect(asked).toEqual([]);
    expect(socket.readyState).toBe(WebSocket.OPEN);
    socket.close();
  });

  it('on a split box, opens nothing for a host whose hello had no good ticket', async () => {
    await start({ openSecret, tickets: new HostTickets() });
    const socket = await connect();
    const closed = closeCode(socket);
    socket.send(hello);
    socket.send(ask(1));
    expect(await closed).toBe(HUB_CLOSE.refused);
    expect(asked).toEqual([]);
  });
});
