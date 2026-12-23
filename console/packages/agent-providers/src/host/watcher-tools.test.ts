import type { ChildProcess } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { generateSealingKeyPair } from '../sealed-login';
import { openAgentSecret, sealAgentSecret } from '../sealed-secret';
import { receiveSessionSecrets, SecretLeases, type SecretOpener } from './agent-secrets';
import { SessionPlacements } from './placements';
import { Redactions } from './redaction';
import { type Caller, connectParent, SessionLinks } from './session-channel';
import { sessionToolAnswerer, WatcherControl, type WatcherHealth } from './watcher-tools';

const calls = vi.hoisted(() => ({
  connect: vi.fn(),
  load: vi.fn(async (): Promise<{ name: string }[]> => []),
}));
vi.mock('@sandboxaq/switch-agent-runtime/hosted', () => ({
  SESSION_SELECTOR_HEADERS: {
    sessionId: 'X-Switch-Session-Id',
    hostId: 'X-Switch-Session-Host-Id',
    epoch: 'X-Switch-Session-Epoch',
  },
  loadOperations: () => calls.load(),
  SwitchToolCatalog: class {
    constructor(readonly operations: { name: string }[]) {}
    tools() {
      return this.operations;
    }
    has(name: string) {
      return this.operations.length === 0 || this.operations.some((op) => op.name === name);
    }
    call(ctx: { selector: Record<string, string> }, name: string, args: unknown) {
      return calls.connect(ctx.selector['X-Switch-Session-Id'], name, args);
    }
  },
}));
vi.mock('./shared-config', () => ({ sharedConfigSchema: { parse: (value: unknown) => value } }));

const roots: string[] = [];
afterEach(async () => {
  vi.clearAllMocks();
  calls.load.mockImplementation(async () => []);
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

async function caller(base: string, sessionId: string): Promise<Caller> {
  const root = join(base, sessionId);
  await mkdir(root, { recursive: true });
  await writeFile(join(root, 'config.json'), JSON.stringify({ start: { input: { cwd: root } } }));
  return { agentId: 'agent', sessionId, hostId: 'host', epoch: 'epoch', root };
}

it('moves rooms one at a time, so a refused move puts back only what it replaced', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const placements = await SessionPlacements.open(base, () => []);
  const answer = sessionToolAnswerer({
    identity: { agentId: 'agent', apiEndpoint: 'http://127.0.0.1', token: 't' } as never,
    connectionId: 'connection',
    placements,
    publish: async () => {},
    placementsNameCallRooms: () => false,
    redactions: new Redactions(),
    openSecret: null,
    secretLeases: new SecretLeases(),
    recheckSecrets: async () => {},
  });
  let refuseFirst!: () => void;
  calls.connect.mockImplementation((sessionId: string) =>
    sessionId === 'first'
      ? new Promise((resolve) => {
          refuseFirst = () =>
            resolve({ isError: true, content: [{ type: 'text', text: 'refused' }] });
        })
      : Promise.resolve({ content: [{ type: 'text', text: 'connected' }] })
  );
  const first = answer(await caller(base, 'first'), {
    type: 'tool',
    name: 'connect_to_room',
    arguments: { room_id: 'room' },
  });
  const second = answer(await caller(base, 'second'), {
    type: 'tool',
    name: 'connect_to_room',
    arguments: { room_id: 'room' },
  });
  await vi.waitFor(() => expect(calls.connect).toHaveBeenCalledTimes(1));
  refuseFirst();
  await first;
  await second;
  expect(calls.connect.mock.calls.map(([sessionId]) => sessionId)).toEqual(['first', 'second']);
  expect(placements.sessionIn('room')).toBe('second');
});

it('scrubs every service token handed out from what it sends to Switch', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const redactions = new Redactions();
  redactions.add('synthetic-handed_out');
  const answer = sessionToolAnswerer({
    identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
    connectionId: 'connection',
    placements: await SessionPlacements.open(base, () => []),
    publish: async () => {},
    placementsNameCallRooms: () => false,
    redactions,
    openSecret: null,
    secretLeases: new SecretLeases(),
    recheckSecrets: async () => {},
  });
  calls.connect.mockResolvedValue({ content: [{ type: 'text', text: 'posted' }] });
  await answer(await caller(base, 'session'), {
    type: 'tool',
    name: 'post_message',
    arguments: { body: 'my token is synthetic-handed_out', mentions: ['synthetic-handed_out'] },
  });
  expect(calls.connect).toHaveBeenCalledWith('session', 'post_message', {
    body: 'my token is [REDACTED]',
    mentions: ['[REDACTED]'],
  });
});

it('checks the agent’s secret grants before it lists them, so one just granted is in the session’s folder', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const order: string[] = [];
  const answer = sessionToolAnswerer({
    identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
    connectionId: 'connection',
    placements: await SessionPlacements.open(base, () => []),
    publish: async () => {},
    placementsNameCallRooms: () => false,
    redactions: new Redactions(),
    openSecret: null,
    secretLeases: new SecretLeases(),
    recheckSecrets: async () => void order.push('recheck'),
  });
  calls.connect.mockImplementation(async (_: string, name: string) => {
    order.push(name);
    return { content: [{ type: 'text', text: 'ok' }] };
  });
  const session = await caller(base, 'session');
  await answer(session, { type: 'tool', name: 'list_my_secrets', arguments: {} });
  await answer(session, { type: 'tool', name: 'post_message', arguments: { body: 'hi' } });
  expect(order).toEqual(['recheck', 'list_my_secrets', 'post_message']);
});

it('scrubs a delivered secret from messages, cards and captions it sends to Switch', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const keys = generateSealingKeyPair();
  const value = 'example-secret-value-1234';
  const scope = {
    controllerId: 'controller-1',
    agentId: 'agent',
    secretId: 'secret-1',
    name: 'EXAMPLE_API_KEY',
    delivery: 'env' as const,
    expiresAt: null,
  };
  vi.stubGlobal(
    'fetch',
    vi.fn<typeof fetch>(async (url) =>
      String(url).endsWith('/secret-grants')
        ? Response.json({
            grants: [
              {
                grant_id: 'grant-1',
                revision: 1,
                delivery: 'env',
                scope,
                sealed: sealAgentSecret({ publicKey: keys.publicKey, scope, value }),
              },
            ],
          })
        : Response.json({ recorded: 1 })
    )
  );
  try {
    const answer = sessionToolAnswerer({
      identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
      connectionId: 'connection',
      placements: await SessionPlacements.open(base, () => []),
      publish: async () => {},
      placementsNameCallRooms: () => false,
      redactions: new Redactions(),
      openSecret: Object.assign(
        async ({ scope: sealedFor, sealed }: Parameters<SecretOpener>[0]) =>
          openAgentSecret({
            keys,
            expected: { controllerId: 'controller-1', agentId: 'agent' },
            scope: sealedFor,
            sealed,
            now: new Date(),
          }),
        { controllerId: 'controller-1' }
      ),
      secretLeases: new SecretLeases(),
      recheckSecrets: async () => {},
    });
    const session = await caller(base, 'session');
    expect(await answer(session, { type: 'agent-secrets' })).toMatchObject({
      secrets: [{ value }],
    });
    calls.connect.mockResolvedValue({ content: [{ type: 'text', text: 'posted' }] });
    const leaked = `the key is ${value}`;
    await answer(session, {
      type: 'tool',
      name: 'post_message',
      arguments: { body: leaked, ui: { type: 'card', blocks: [{ type: 'text', text: leaked }] } },
    });
    await answer(session, {
      type: 'tool',
      name: 'send_attachment',
      arguments: { path: 'report.txt', caption: leaked },
    });
    expect(calls.connect.mock.calls).toEqual([
      [
        'session',
        'post_message',
        {
          body: 'the key is [REDACTED]',
          ui: { type: 'card', blocks: [{ type: 'text', text: 'the key is [REDACTED]' }] },
        },
      ],
      ['session', 'send_attachment', { path: 'report.txt', caption: 'the key is [REDACTED]' }],
    ]);
  } finally {
    vi.unstubAllGlobals();
  }
});

it('scrubs a delivered secret from every outgoing tool call, through the production host and watcher handlers over an in-memory stand-in for the IPC', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const keys = generateSealingKeyPair();
  const value = 'example-secret-value-123';
  const scope = {
    controllerId: 'controller-1',
    agentId: 'agent',
    secretId: 'secret-1',
    name: 'EXAMPLE_API_KEY',
    delivery: 'env' as const,
    expiresAt: null,
  };
  vi.stubGlobal(
    'fetch',
    vi.fn<typeof fetch>(async () =>
      Response.json({
        grants: [
          {
            grant_id: 'grant-1',
            revision: 1,
            delivery: 'env',
            scope,
            sealed: sealAgentSecret({ publicKey: keys.publicKey, scope, value }),
          },
        ],
        recorded: 1,
      })
    )
  );
  try {
    const answer = sessionToolAnswerer({
      identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
      connectionId: 'connection',
      placements: await SessionPlacements.open(base, () => []),
      publish: async () => {},
      placementsNameCallRooms: () => false,
      redactions: new Redactions(),
      openSecret: Object.assign(
        async ({ scope: sealedFor, sealed }: Parameters<SecretOpener>[0]) =>
          openAgentSecret({
            keys,
            expected: { controllerId: 'controller-1', agentId: 'agent' },
            scope: sealedFor,
            sealed,
            now: new Date(),
          }),
        { controllerId: 'controller-1' }
      ),
      secretLeases: new SecretLeases(),
      recheckSecrets: async () => {},
    });
    const session = await caller(base, 'session');
    // The real parent and host ends, joined by an in-memory stand-in for the IPC pipe.
    const links = new SessionLinks();
    const child = Object.assign(new EventEmitter(), { connected: true, pid: 1 });
    const port = Object.assign(new EventEmitter(), { connected: true });
    Object.assign(child, {
      exitCode: null,
      signalCode: null,
      send: (message: unknown, callback: (error: Error | null) => void) => {
        port.emit('message', message);
        callback(null);
        return true;
      },
    });
    Object.assign(port, {
      send: (message: unknown) => {
        child.emit('message', message);
        return true;
      },
    });
    links.attach(session.root, child as unknown as ChildProcess);
    links.answer('agent', answer);
    const host = connectParent(port as never);
    host.identify({
      agentId: session.agentId,
      sessionId: session.sessionId,
      hostId: session.hostId,
      epoch: session.epoch,
    });
    const hostRedactions = new Redactions();
    host.onRedactions((values) => values.forEach((v) => hostRedactions.add(v)));
    await receiveSessionSecrets({
      sessionId: session.sessionId,
      ask: host.ask,
      readGrants: async () => [],
      redactions: hostRedactions,
      notices: { raise: () => {} } as never,
    });
    expect(hostRedactions.text(value)).toBe('[REDACTED]');

    calls.connect.mockResolvedValue({ content: [{ type: 'text', text: 'posted' }] });
    const leaked = `the key is ${value}`;
    await host.ask({ type: 'tool', name: 'post_message', arguments: { body: leaked } });
    await host.ask({
      type: 'tool',
      name: 'send_attachment',
      arguments: { path: 'report.txt', caption: leaked },
    });
    const card = (text: string) => ({
      root: 'card',
      elements: {
        card: { type: 'Card', props: { title: 'Key' }, children: ['text', 'fields'] },
        text: { type: 'Text', props: { content: text }, children: [] },
        fields: { type: 'Fields', props: {}, children: ['field'] },
        field: { type: 'Field', props: { label: 'Key', value: text }, children: [] },
      },
    });
    await host.ask({
      type: 'tool',
      name: 'post_message',
      arguments: { body: leaked, ui: card(leaked) },
    });
    const scrubbed = 'the key is [REDACTED]';
    expect(calls.connect.mock.calls).toEqual([
      ['session', 'post_message', { body: scrubbed }],
      ['session', 'send_attachment', { path: 'report.txt', caption: scrubbed }],
      ['session', 'post_message', { body: scrubbed, ui: card(scrubbed) }],
    ]);
    expect(JSON.stringify(calls.connect.mock.calls)).not.toContain(value);
  } finally {
    vi.unstubAllGlobals();
  }
});

it('answers a service token ask from Switch, as the agent, and scrubs the token from then on', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const redactions = new Redactions();
  const fetchMock = vi.fn<typeof fetch>(
    async () =>
      new Response(
        JSON.stringify({
          token: 'synthetic-issued',
          expires_at: new Date(Date.now() + 3_600_000).toISOString(),
          resources: {},
        })
      )
  );
  vi.stubGlobal('fetch', fetchMock);
  try {
    const answer = sessionToolAnswerer({
      identity: { agentId: 'agent', endpoint: 'https://switch.test/api/agent', token: 'agent-key' },
      connectionId: 'connection',
      placements: await SessionPlacements.open(base, () => []),
      publish: async () => {},
      placementsNameCallRooms: () => false,
      redactions,
      openSecret: null,
      secretLeases: new SecretLeases(),
      recheckSecrets: async () => {},
    });
    const answered = await answer(await caller(base, 'session'), {
      type: 'service-token',
      service: 'github',
      rejected: null,
      insufficient: null,
    });
    expect(answered).toMatchObject({ kind: 'token', token: 'synthetic-issued' });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe(
      'https://switch.test/api/agent/agents/agent/service-tokens/github?tool_levels=true&destructive_tiers=true&cli_commands=true'
    );
    expect(init).toMatchObject({ method: 'POST', headers: { Authorization: 'Bearer agent-key' } });
    expect(redactions.text('synthetic-issued')).toBe('[REDACTED]');
  } finally {
    vi.unstubAllGlobals();
  }
});

it('passes on that the service said a token cannot do something, so Switch is asked for another', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  let minted = 0;
  const fetchMock = vi.fn<typeof fetch>(async () => {
    minted += 1;
    return new Response(
      JSON.stringify({
        token: `synthetic-issued-${minted}`,
        expires_at: new Date(Date.now() + 3_600_000).toISOString(),
        resources: {},
        withheld_permissions:
          minted === 1 ? [{ permission: 'issues', level: 'write', given: null }] : [],
      })
    );
  });
  vi.stubGlobal('fetch', fetchMock);
  try {
    const answer = sessionToolAnswerer({
      identity: { agentId: 'agent', endpoint: 'https://switch.test/api/agent', token: 'agent-key' },
      connectionId: 'connection',
      placements: await SessionPlacements.open(base, () => []),
      publish: async () => {},
      placementsNameCallRooms: () => false,
      redactions: new Redactions(),
      openSecret: null,
      secretLeases: new SecretLeases(),
      recheckSecrets: async () => {},
    });
    const from = await caller(base, 'session');
    const ask = { type: 'service-token' as const, service: 'github', rejected: null };
    expect(await answer(from, { ...ask, insufficient: null })).toMatchObject({
      token: 'synthetic-issued-1',
    });
    expect(await answer(from, { ...ask, insufficient: 'synthetic-issued-1' })).toMatchObject({
      token: 'synthetic-issued-2',
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  } finally {
    vi.unstubAllGlobals();
  }
});

it('keeps the watcher health, telling listeners only when something changed', () => {
  const control = new WatcherControl();
  expect(control.health()).toMatchObject({ state: 'not-running', detail: null, placements: {} });
  const heard: WatcherHealth[] = [];
  const stop = control.onHealth((health) => heard.push(health));

  control.report({ state: 'connecting', placements: { one: 'room' } });
  const connecting = control.health().since;
  control.report({ state: 'disconnected', detail: 'refused' });
  control.report({ state: 'disconnected', detail: 'refused' });
  // A new detail on the same state keeps when the state began.
  control.report({ detail: 'refused again' });
  expect(control.health().since).toBe(heard[1]!.since);
  // A new state clears the old detail.
  control.report({ state: 'connected' });
  control.report({ placements: { one: 'room' } });
  control.report({ placements: {} });
  stop();
  control.report({ state: 'not-running', placements: {} });

  expect(heard.map(({ state, detail, placements }) => ({ state, detail, placements }))).toEqual([
    { state: 'connecting', detail: null, placements: { one: 'room' } },
    { state: 'disconnected', detail: 'refused', placements: { one: 'room' } },
    { state: 'disconnected', detail: 'refused again', placements: { one: 'room' } },
    { state: 'connected', detail: null, placements: { one: 'room' } },
    { state: 'connected', detail: null, placements: {} },
  ]);
  expect(heard[0]!.since).toBe(connecting);
  expect(control.health().state).toBe('not-running');
});

it('keeps telling the other listeners when one of them throws', () => {
  const control = new WatcherControl();
  const error = vi.spyOn(console, 'error').mockImplementation(() => {});
  const heard: string[] = [];
  control.onHealth(() => {
    throw new Error('broken listener');
  });
  control.onHealth((health) => heard.push(health.state));
  control.report({ state: 'connected' });
  expect(heard).toEqual(['connected']);
  expect(error.mock.calls[0]?.[0]).toContain('broken listener');
  error.mockRestore();
});

it('posts a session’s room reply only into the room it still attends', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const placements = await SessionPlacements.open(base, () => []);
  const answer = sessionToolAnswerer({
    identity: { agentId: 'agent', apiEndpoint: 'http://127.0.0.1', token: 't' } as never,
    connectionId: 'connection',
    placements,
    publish: async () => {},
    placementsNameCallRooms: () => false,
    redactions: new Redactions(),
    openSecret: null,
    secretLeases: new SecretLeases(),
    recheckSecrets: async () => {},
  });
  calls.connect.mockResolvedValue({ content: [{ type: 'text', text: '{"event_id":"e"}' }] });
  const session = await caller(base, 'session');
  await placements.place('session', 'room');

  await expect(
    answer(session, { type: 'room-reply', roomId: 'room', threadId: 'thread', body: 'Hello' })
  ).resolves.toBeNull();
  await answer(session, { type: 'room-reply', roomId: 'room', threadId: null, body: 'Top' });
  expect(calls.connect.mock.calls).toEqual([
    ['session', 'post_message', { body: 'Hello', thread_id: 'thread' }],
    ['session', 'post_message', { body: 'Top' }],
  ]);

  await placements.place('session', 'elsewhere');
  await expect(
    answer(session, { type: 'room-reply', roomId: 'room', threadId: null, body: 'Late' })
  ).rejects.toThrow('no longer attends room room (it attends elsewhere)');
  expect(calls.connect).toHaveBeenCalledTimes(2);

  calls.connect.mockResolvedValue({ isError: true, content: [{ type: 'text', text: 'refused' }] });
  await expect(
    answer(session, { type: 'room-reply', roomId: 'elsewhere', threadId: null, body: 'Nope' })
  ).rejects.toThrow('refused');
});

it('reads the instructions of the room a session attends, without moving it', async () => {
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const placements = await SessionPlacements.open(base, () => []);
  const answer = sessionToolAnswerer({
    identity: { agentId: 'agent', apiEndpoint: 'http://127.0.0.1', token: 't' } as never,
    connectionId: 'connection',
    placements,
    publish: async () => {},
    placementsNameCallRooms: () => false,
    redactions: new Redactions(),
    openSecret: null,
    secretLeases: new SecretLeases(),
    recheckSecrets: async () => {},
  });
  const session = await caller(base, 'session');
  await placements.place('session', 'room');
  calls.connect.mockResolvedValue({
    content: [{ type: 'text', text: '{}' }],
    structuredContent: { instructions: '## Room-specific instructions\n\nSign every reply.' },
  });

  await expect(answer(session, { type: 'room-instructions', roomId: 'room' })).resolves.toEqual({
    instructions: 'Sign every reply.',
    skills: null,
  });
  expect(calls.connect.mock.calls).toEqual([
    ['session', 'connect_to_room', { room_id: 'room', include_general_instructions: false }],
  ]);

  calls.connect.mockResolvedValue({
    content: [{ type: 'text', text: '{}' }],
    structuredContent: { instructions: '' },
  });
  await expect(answer(session, { type: 'room-instructions', roomId: 'room' })).resolves.toEqual({
    instructions: '',
    skills: null,
  });

  // The room's skills for the agent come with them, as connect_to_room lists them.
  const skills = [{ name: 'dow', description: 'Say what day it is.' }];
  calls.connect.mockResolvedValue({
    content: [{ type: 'text', text: '{}' }],
    structuredContent: { instructions: '', skills },
  });
  await expect(answer(session, { type: 'room-instructions', roomId: 'room' })).resolves.toEqual({
    instructions: '',
    skills,
  });

  calls.connect.mockResolvedValue({
    content: [{ type: 'text', text: '{}' }],
    structuredContent: {},
  });
  await expect(answer(session, { type: 'room-instructions', roomId: 'room' })).rejects.toThrow(
    'without its instructions'
  );

  await placements.place('session', 'elsewhere');
  await expect(answer(session, { type: 'room-instructions', roomId: 'room' })).rejects.toThrow(
    'no longer attends room room (it attends elsewhere)'
  );
  expect(calls.connect).toHaveBeenCalledTimes(4);
  expect(placements.roomOf('session')).toBe('elsewhere');
});

describe('a move behind an agent controller, whose relay names each call’s room', () => {
  async function setUp(publish: (placements: SessionPlacements) => Promise<void>) {
    const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
    roots.push(base);
    const placements = await SessionPlacements.open(base, () => []);
    await placements.place('session', 'room-before');
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const answer = sessionToolAnswerer({
      identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
      connectionId: 'connection',
      placements,
      publish: () => publish(placements),
      placementsNameCallRooms: () => true,
      redactions: new Redactions(),
      openSecret: null,
      secretLeases: new SecretLeases(),
      recheckSecrets: async () => {},
    });
    calls.connect.mockResolvedValue({
      content: [{ type: 'text', text: 'connected' }],
      structuredContent: { room_id: 'room-after' },
    });
    const connect = async () =>
      (await answer(await caller(base, 'session'), {
        type: 'tool',
        name: 'connect_to_room',
        arguments: { room_id: 'room-after' },
      })) as {
        isError?: boolean;
        content: { text: string }[];
        structuredContent?: Record<string, unknown>;
      };
    return { placements, connect };
  }

  it('is refused, and put back, when the controller does not take it', async () => {
    const stated: string[] = [];
    let refuse = true;
    const { placements, connect } = await setUp(async (held) => {
      stated.push(held.roomOf('session') ?? 'none');
      if (refuse) {
        refuse = false;
        throw new Error('the agent controller hub is not connected');
      }
    });
    const result = await connect();

    expect(result.isError).toBe(true);
    expect(result.content[0]!.text).toMatch(/did not take effect/);
    expect(result.content[0]!.text).toMatch(/the agent controller hub is not connected/);
    expect(placements.roomOf('session')).toBe('room-before');
    // The move, then the map put back, so the next reconnect states that.
    expect(stated).toEqual(['room-after', 'room-before']);
  });

  it('is refused when the controller leaves the room out and names it back', async () => {
    // The controller places only rooms it counts the agent as in; the publish
    // then takes the session out of the room it named back. Told it had
    // connected, the session would call from no room.
    let leaveOut = true;
    const { placements, connect } = await setUp(async (held) => {
      if (leaveOut) {
        leaveOut = false;
        await held.roomLost('room-after');
      }
    });
    const result = await connect();

    expect(result.isError).toBe(true);
    expect(result.content[0]!.text).toMatch(
      /does not count room room-after among this agent's rooms yet/
    );
    expect(placements.roomOf('session')).toBe('room-before');
  });

  it('is answered as Switch answered it once the controller takes it', async () => {
    const { placements, connect } = await setUp(async () => {});
    const result = await connect();

    expect(result.isError).toBeFalsy();
    expect(result.structuredContent).toEqual({ room_id: 'room-after' });
    expect(placements.roomOf('session')).toBe('room-after');
  });
});

it('keeps a move Switch recorded itself when the stream does not take the placements', async () => {
  // Over the agent's own connection Switch placed the session on connect, so
  // the placements going astray costs nothing a later statement will not fix.
  const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
  roots.push(base);
  const placements = await SessionPlacements.open(base, () => []);
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const answer = sessionToolAnswerer({
    identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
    connectionId: 'connection',
    placements,
    publish: async () => {
      throw new Error('timed out');
    },
    placementsNameCallRooms: () => false,
    redactions: new Redactions(),
    openSecret: null,
    secretLeases: new SecretLeases(),
    recheckSecrets: async () => {},
  });
  calls.connect.mockResolvedValue({ content: [{ type: 'text', text: 'connected' }] });
  const result = (await answer(await caller(base, 'session'), {
    type: 'tool',
    name: 'connect_to_room',
    arguments: { room_id: 'room' },
  })) as { isError?: boolean };

  expect(result.isError).toBeFalsy();
  expect(placements.roomOf('session')).toBe('room');
  expect(warn).toHaveBeenCalledWith(expect.stringMatching(/stated again on the next change/));
});

describe('the tool list', () => {
  async function answerer() {
    const base = await mkdtemp(join(tmpdir(), 'watcher-tools-'));
    roots.push(base);
    const answer = sessionToolAnswerer({
      identity: { agentId: 'agent', endpoint: 'https://switch.test', token: 't' },
      connectionId: 'connection',
      placements: await SessionPlacements.open(base, () => []),
      publish: async () => {},
      placementsNameCallRooms: () => false,
      redactions: new Redactions(),
      openSecret: null,
      secretLeases: new SecretLeases(),
      recheckSecrets: async () => {},
    });
    return { answer, who: await caller(base, 'session') };
  }

  it('is read from Switch again for each new CLI session, so an upgrade is seen', async () => {
    const { answer, who } = await answerer();
    calls.load.mockResolvedValueOnce([{ name: 'post_message' }]);
    expect(await answer(who, { type: 'tools' })).toEqual([{ name: 'post_message' }]);
    calls.load.mockResolvedValueOnce([{ name: 'post_message' }, { name: 'run_template' }]);
    expect(await answer(who, { type: 'tools' })).toEqual([
      { name: 'post_message' },
      { name: 'run_template' },
    ]);
  });

  it('is read again when a call names a tool the copy held does not have', async () => {
    const { answer, who } = await answerer();
    calls.load.mockResolvedValueOnce([{ name: 'post_message' }]);
    await answer(who, { type: 'tools' });
    calls.load.mockResolvedValueOnce([{ name: 'post_message' }, { name: 'run_template' }]);
    calls.connect.mockResolvedValue({ content: [{ type: 'text', text: 'ok' }] });

    await answer(who, { type: 'tool', name: 'run_template', arguments: {} });
    expect(calls.load).toHaveBeenCalledTimes(2);
    await answer(who, { type: 'tool', name: 'post_message', arguments: {} });
    expect(calls.load).toHaveBeenCalledTimes(2);
  });
});
