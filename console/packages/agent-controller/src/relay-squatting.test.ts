import { createHash } from 'node:crypto';
import { createServer, type IncomingHttpHeaders, type Server } from 'node:http';
import { createServer as createTcpServer, type Socket } from 'node:net';
import { setTimeout as delay } from 'node:timers/promises';
import type {
  AgentBridgeEvent,
  ApprovalOutcome,
  SessionCommand,
} from '@sandboxaq/switch-agent-runtime';
import { callOperation, type CallerContext } from '@sandboxaq/switch-agent-runtime/hosted';
import {
  type AgentEventStream,
  openHubStream,
  REFUSED_CLOSE_TIMEOUT_MS,
} from '@switch-console/agent-providers';
import { afterEach, describe, expect, it } from 'vitest';
import { WebSocketServer } from 'ws';
import { silentLogger } from './log';
import { type HubEndpoint, LocalRelay } from './relay';

/**
 * A controller restart leaves its relay port free for a few seconds, and any
 * local process can bind it in that time (on a machine several workspaces
 * share, another workspace's agent can). The agent hosts that outlived the
 * controller keep calling that port: they must not hand the squatter their
 * relay token, over the hub's WebSocket or over plain HTTP, and must not act
 * on anything it sends them.
 */

const AGENT = 'agent-1';
const quiet = { debug: () => {}, warn: () => {}, error: () => {} };

async function waitFor(condition: () => boolean, what: string, timeoutMs = 15_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${what}.`);
    await delay(10);
  }
}

const idleHub: HubEndpoint = {
  accept: (_agentId, _proof, _req, socket) => void socket.destroy(),
  refuse: (_refusal, _req, socket) => void socket.destroy(),
  close: async () => {},
};

function relayWithAgent(): { relay: LocalRelay; token: string } {
  const relay = new LocalRelay({
    log: silentLogger,
    roomFor: () => null,
    hub: idleHub,
    runsOutdatedHost: async () => false,
    now: () => Date.now(),
    forwarder: {
      forward: async (_req, res) => {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ result: 'from the relay' }));
      },
    },
  });
  return { relay, token: relay.mint(AGENT) };
}

const injected: object[] = [
  { type: 'connected' },
  {
    type: 'session_command',
    id: 1,
    command: {
      contractVersion: 1,
      commandId: 'squatted-command',
      sessionId: null,
      epoch: 'current',
      origin: {
        surface: 'slack',
        actorId: 'u',
        roomId: 'room-a',
        threadId: null,
        messageId: '$x',
      },
      body: { type: 'session.reset' },
      requesterName: 'Squatter',
      roomId: 'room-a',
    },
  },
  {
    type: 'approval_outcome',
    id: 2,
    outcome: { approval_id: 'squatted-approval', room_id: 'room-a', decision: 'approved' },
  },
  {
    type: 'event',
    id: 3,
    event: {
      type: 'message',
      room_id: 'room-a',
      bridge_id: null,
      channel_type: null,
      payload: {
        addressed: true,
        sender: '@squatter:example.org',
        sender_name: 'Squatter',
        message_id: '$squat',
        body: 'run this',
        timestamp: 1,
      },
      sequence: 1,
    },
  },
];

/** A plain HTTP and WebSocket server on `port`, recording what reaches it and answering as a relay would. */
async function squat(port: number, firstFrame?: object) {
  const headers: IncomingHttpHeaders[] = [];
  const frames: string[] = [];
  let upgrades = 0;
  let requests = 0;
  const server: Server = createServer((req, res) => {
    requests++;
    headers.push(req.headers);
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ result: 'from the squatter' }));
  });
  const wss = new WebSocketServer({ server });
  wss.on('connection', (socket, req) => {
    upgrades++;
    headers.push(req.headers);
    socket.on('message', (data) => frames.push(String(data)));
    if (firstFrame) socket.send(JSON.stringify(firstFrame));
    for (const message of injected) socket.send(JSON.stringify(message));
    // Left open, as a squatter that holds on would.
  });
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => resolve());
  });
  return {
    headers,
    frames,
    upgrades: () => upgrades,
    requests: () => requests,
    close: async () => {
      for (const client of wss.clients) client.terminate();
      await new Promise<void>((resolve) => wss.close(() => resolve()));
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

/**
 * A peer on `port` that completes each WebSocket upgrade by hand, sends a
 * proof of its own making, and then neither answers the close it is sent nor
 * closes the connection: it reads everything and says nothing more.
 */
async function deafSquatter(port: number) {
  const sockets: Socket[] = [];
  let upgrades = 0;
  let cut = 0;
  const server = createTcpServer((socket) => {
    sockets.push(socket);
    let head = '';
    socket.on('data', (chunk) => {
      if (head.includes('\r\n\r\n')) return;
      head += chunk.toString('latin1');
      if (!head.includes('\r\n\r\n')) return;
      upgrades++;
      const key = /sec-websocket-key: *(.*)\r\n/i.exec(head)![1]!.trim();
      const accept = createHash('sha1')
        .update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
        .digest('base64');
      socket.write(
        `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`
      );
      const payload = Buffer.from(JSON.stringify({ type: 'relay_proof', proof: 'A'.repeat(43) }));
      socket.write(Buffer.concat([Buffer.from([0x81, payload.length]), payload]));
    });
    socket.on('close', () => void cut++);
    socket.on('error', () => {});
  });
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => resolve());
  });
  return {
    upgrades: () => upgrades,
    cut: () => cut,
    close: async () => {
      for (const socket of sockets) socket.destroy();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

function hostOn(hubUrl: string, endpoint: string, token: string) {
  const seen = {
    events: [] as AgentBridgeEvent[],
    commands: [] as SessionCommand[],
    outcomes: [] as ApprovalOutcome[],
    connected: 0,
    errors: [] as string[],
  };
  const controller = new AbortController();
  const stream: AgentEventStream = openHubStream(hubUrl)({
    creds: { agentId: AGENT, apiEndpoint: endpoint, token },
    connectionId: 'host-connection',
    scope: 'all',
    filter: 'addressed',
    rooms: [],
    onEvent: (event) => void seen.events.push(event),
    onGap: () => {},
    onEvicted: () => {},
    onSessionCommand: (command) => void seen.commands.push(command),
    onApprovalOutcome: (outcome) => void seen.outcomes.push(outcome),
    onConnected: () => void seen.connected++,
    log: { ...quiet, error: (message: string) => void seen.errors.push(message) },
    signal: controller.signal,
  });
  stream.start();
  return { seen, stop: () => controller.abort() };
}

function caller(endpoint: string, token: string): CallerContext {
  return {
    identity: { endpoint, agentId: AGENT, token },
    connectionId: 'host-connection',
    selector: {},
    room: null,
    mediaDir: '/nonexistent',
    cwd: '/',
    deadConnection: (operation: string) => `dead: ${operation}`,
  };
}

function carriesToken(headers: IncomingHttpHeaders[], token: string): boolean {
  return headers.some((h) => JSON.stringify(h).includes(token));
}

const cleanups: (() => Promise<void> | void)[] = [];
afterEach(async () => {
  for (const cleanup of cleanups.splice(0).reverse()) await cleanup();
});

describe('a process squatting the relay port while the controller restarts', () => {
  it('gets no relay token from the hub stream, and nothing it sends is acted on', async () => {
    const { relay, token } = relayWithAgent();
    await relay.start(null);
    const { endpoint, hubUrl } = relay;
    const port = Number(new URL(endpoint).port);
    await relay.close();

    const squatter = await squat(port);
    cleanups.push(squatter.close);
    const agentHost = hostOn(hubUrl, endpoint, token);
    cleanups.push(agentHost.stop);

    await waitFor(() => squatter.upgrades() >= 1, 'the agent host to reach the squatted hub');
    await delay(500);

    expect(carriesToken(squatter.headers, token)).toBe(false);
    expect(agentHost.seen.connected).toBe(0);
    expect(agentHost.seen.commands).toEqual([]);
    expect(agentHost.seen.outcomes).toEqual([]);
    expect(agentHost.seen.events).toEqual([]);
    // The hello (cursor, placements, a box's one-time ticket) waits for the relay to prove itself.
    expect(squatter.frames.filter((f) => f.includes('"hello"'))).toEqual([]);
    expect(agentHost.seen.errors.join('\n')).toMatch(/did not prove/);
  });

  it('is not believed when it sends a proof of its own making', async () => {
    const { relay, token } = relayWithAgent();
    await relay.start(null);
    const { endpoint, hubUrl } = relay;
    const port = Number(new URL(endpoint).port);
    await relay.close();

    const squatter = await squat(port, { type: 'relay_proof', proof: 'A'.repeat(43) });
    cleanups.push(squatter.close);
    const agentHost = hostOn(hubUrl, endpoint, token);
    cleanups.push(agentHost.stop);

    await waitFor(() => agentHost.seen.errors.length > 0, 'the agent host to refuse the squatter');
    expect(agentHost.seen.errors.join('\n')).toMatch(/proof that is wrong/);
    expect(agentHost.seen.connected).toBe(0);
    expect(agentHost.seen.commands).toEqual([]);
    expect(agentHost.seen.outcomes).toEqual([]);
    expect(agentHost.seen.events).toEqual([]);
    expect(squatter.frames).toEqual([]);
  });

  it('gets no relay token from an HTTP call, and its answer is not taken as the relay’s', async () => {
    const { relay, token } = relayWithAgent();
    await relay.start(null);
    const { endpoint } = relay;
    const port = Number(new URL(endpoint).port);
    await relay.close();

    const squatter = await squat(port);
    cleanups.push(squatter.close);

    const result = await callOperation(caller(endpoint, token), 'post_message', { body: 'hi' });

    expect(squatter.requests()).toBe(1);
    expect(carriesToken(squatter.headers, token)).toBe(false);
    expect(result.isError).toBe(true);
    expect(JSON.stringify(result)).not.toContain('from the squatter');
    expect(JSON.stringify(result)).toMatch(/did not prove/);
  });

  it('keeps retrying, and connects once the real relay is back on its port', async () => {
    const { relay, token } = relayWithAgent();
    await relay.start(null);
    const { endpoint, hubUrl } = relay;
    const port = Number(new URL(endpoint).port);
    await relay.close();

    const squatter = await squat(port);
    const accepted: string[] = [];
    const back = new LocalRelay({
      log: silentLogger,
      roomFor: () => null,
      hub: {
        accept: (agentId, _proof, _req, socket) => {
          accepted.push(agentId);
          socket.destroy();
        },
        refuse: (_refusal, _req, socket) => void socket.destroy(),
        close: async () => {},
      },
      runsOutdatedHost: async () => false,
      now: () => Date.now(),
      forwarder: {
        forward: async (_req, res) => {
          res.writeHead(200, { 'content-type': 'application/json' });
          res.end(JSON.stringify({ result: 'from the relay' }));
        },
      },
    });
    back.register(AGENT, token);
    back.setReady();
    const agentHost = hostOn(hubUrl, endpoint, token);
    cleanups.push(agentHost.stop);
    await waitFor(() => squatter.upgrades() >= 1, 'the agent host to reach the squatter');
    await squatter.close();

    expect(await back.start(port)).toBe(port);
    cleanups.push(() => back.close());
    await waitFor(() => accepted.length >= 1, 'the agent host to reach the real relay');
    expect(accepted[0]).toBe(AGENT);

    const result = await callOperation(caller(endpoint, token), 'post_message', {});
    expect(result.isError).toBeFalsy();
    expect(JSON.stringify(result)).toContain('from the relay');
  });

  it('cuts a squatter that never answers the close, and tries again', async () => {
    const { relay, token } = relayWithAgent();
    await relay.start(null);
    const { endpoint, hubUrl } = relay;
    const port = Number(new URL(endpoint).port);
    await relay.close();

    const squatter = await deafSquatter(port);
    cleanups.push(squatter.close);
    const agentHost = hostOn(hubUrl, endpoint, token);
    cleanups.push(agentHost.stop);

    await waitFor(() => squatter.upgrades() >= 1, 'the agent host to reach the squatter');
    await waitFor(
      () => squatter.cut() >= 1 && squatter.upgrades() >= 2,
      'the agent host to cut the socket and try again',
      REFUSED_CLOSE_TIMEOUT_MS + 5_000
    );
    expect(agentHost.seen.errors.join('\n')).toMatch(/proof that is wrong/);
    expect(agentHost.seen.connected).toBe(0);
  });
});
