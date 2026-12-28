import type { ChildProcess } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { EventEmitter } from 'node:events';
import type * as fsPromises from 'node:fs/promises';
import {
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rename,
  rm,
  stat,
  utimes,
  writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type * as runtime from '@sandboxaq/switch-agent-runtime';
import type { AgentBridgeEvent, SwitchEventStreamDeps } from '@sandboxaq/switch-agent-runtime';
import fc from 'fast-check';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { generateSealingKeyPair } from '../sealed-login';
import { sealAgentSecret, type SecretScope } from '../sealed-secret';
import { removeTestRoot } from '../testing/remove-test-root';
import {
  MAX_HOST_RESTARTS,
  type OpenAgentStream,
  stopSupersededSessions,
  openSwitchStream,
  runAgentHost,
  AgentHostAssignments,
  definitionChanged,
  sessionConfigAt,
  supersededSessions,
  withDefinitionOf,
} from './agent-host';
import type { AgentStreamDeps } from './agent-host';
import type { Handoff } from './handoff';
import { ensureSharedProcess, type Supervision } from './launch';
import type * as ownerJudgeModule from './owner-judge';
import { replaceFile } from './replace-file';
import { roomInboxHolds } from './room-inbox';
import { RoomWaitList } from './room-wait';
import { type SessionRequest, SessionLinks } from './session-channel';
import {
  SessionRoom,
  STOPPED_WAITING_FOR_A_SESSION_MESSAGE,
  WAITING_FOR_A_SESSION_MESSAGE,
} from './session-room';
import { createSessionSecretsDir, sessionSecretsDir } from './session-secret-files';
import type * as sessionServices from './session-services';
import { sharedConfigSchema } from './shared-config';
import {
  SKILL_INDEX_FILE,
  splitSkillIndex,
  withSkillIndexFile,
  writeSkillIndexFile,
} from './skill-index-file';
import { clearTakenOver, recordTakenOver } from './taken-over';
import { SESSION_STARTING_MESSAGE, WatcherControl } from './watcher-tools';

const paths = vi.hoisted(() => ({ root: '' }));
const supervisors = vi.hoisted(() => new Map<string, { build: unknown }>());
// Longer than `eventually` waits, so a slow machine fails on what it waited for, not the clock.
// Windows gets more of both (as ownership-lock.test.ts already does): its
// watchers and its file system deliver changes later under a loaded runner
// than a loaded Linux or macOS one does, and a test here can wait on several
// of them in a row.
vi.setConfig({ testTimeout: process.platform === 'win32' ? 60_000 : 20_000 });

/** Every path this file's module graph read with `readFile`, so a test can say what was read. */
const reads = vi.hoisted(() => [] as string[]);
vi.mock('node:fs/promises', async (importOriginal) => {
  const actual = await importOriginal<typeof fsPromises>();
  return {
    ...actual,
    readFile: ((path: Parameters<typeof actual.readFile>[0], ...rest: unknown[]) => {
      reads.push(String(path));
      return (actual.readFile as (...args: unknown[]) => unknown)(path, ...rest);
    }) as typeof actual.readFile,
  };
});
/**
 * Whether saved ids are judged as on Linux outside a box (`ownerJudge`). Off,
 * they are not, as on macOS, whatever this runs on.
 */
const judging = vi.hoisted(() => ({ on: false }));
vi.mock('./owner-judge', async (importOriginal) => {
  const actual = await importOriginal<typeof ownerJudgeModule>();
  return { ...actual, ownerJudge: () => actual.ownerJudge(judging.on ? 'linux' : 'darwin') };
});
vi.mock('./launch', () => ({
  sharedSessionRoot: (id: string) => join(paths.root, id),
  sharedSessionsBase: () => paths.root,
  liveSupervisor: (root: string) => Promise.resolve(supervisors.get(root) ?? null),
  ensureSharedProcess: vi.fn(),
}));
/** The shape of the agent's grants as the watcher reads them; null reads as unknown. */
const grantsNow = vi.hoisted(() => ({ shape: null as string | null }));
vi.mock('./session-services', async (importOriginal) => ({
  ...(await importOriginal<typeof sessionServices>()),
  GRANTS_CHECK_MS: 20,
  currentServicesShape: async () => grantsNow.shape,
}));
const streams = vi.hoisted(() => [] as AgentStreamDeps[]);
const declarations = vi.hoisted(() => [] as boolean[]);
/** Every placements map the watcher stated to Switch, in order. */
const published = vi.hoisted(() => [] as Record<string, string>[]);
const placementsRefusal = vi.hoisted(() => ({
  error: null as Error | null,
  refusedRooms: [] as string[],
}));
vi.mock('@sandboxaq/switch-agent-runtime', async (importOriginal) => {
  const original = await importOriginal<typeof runtime>();
  return {
    ...original,
    SwitchEventStream: class {
      constructor(private readonly deps: SwitchEventStreamDeps) {
        streams.push(deps);
        declarations.push(deps.spawnCapable === true);
      }
      start(): void {}
      setSpawnCapable(capable: boolean): void {
        declarations.push(capable);
      }
      async replacePlacements(
        placements: Record<string, string>
      ): Promise<{ refusedRooms: string[] }> {
        published.push(structuredClone(placements));
        if (placementsRefusal.error) throw placementsRefusal.error;
        return { refusedRooms: placementsRefusal.refusedRooms };
      }
    },
  };
});

const roots: string[] = [];
afterEach(async () => {
  streams.length = 0;
  declarations.length = 0;
  published.length = 0;
  placementsRefusal.error = null;
  placementsRefusal.refusedRooms = [];
  vi.useRealTimers();
  vi.unstubAllGlobals();
  supervisors.clear();
  vi.mocked(ensureSharedProcess).mockReset();
  vi.restoreAllMocks();
  for (const root of roots.splice(0)) await removeTestRoot(root);
});

type HostChild = EventEmitter & {
  connected: boolean;
  send: (message: unknown, callback: (error: Error | null) => void) => boolean;
};

/**
 * The session hosts a watcher is the parent of, as it sees them over IPC. A
 * host is attached to its link when `start` is called — what the supervisor
 * does on spawning one — says it is ready straight away, and records every
 * request it is sent. It answers each one unless told to `drop` them, in which
 * case it stops before answering, as a host that crashed would.
 */
function sessionHosts() {
  const links = new SessionLinks();
  const children = new Map<string, HostChild>();
  const requests: { root: string; request: SessionRequest }[] = [];
  const answers: { id: number; ok: boolean; value?: unknown; error?: string }[] = [];
  let nextAsk = 0;
  const hosts = {
    links,
    requests,
    drop: false,
    /**
     * When set, each host started fails before it is ready, recording this
     * as why — what a host whose provider CLI is not signed in does.
     */
    fail: null as string | null,
    supervision: {
      build: 'build',
      start: async () => {},
      stop: async () => {},
      links,
    } as Supervision,
    /** Starts a host at `root` unless one is running there already. */
    start: async (root: string): Promise<{ created: boolean }> => {
      if (links.ready(root)) return { created: false };
      const child = new EventEmitter() as HostChild;
      child.connected = true;
      child.send = (message, callback) => {
        callback(null);
        if ((message as { kind: string }).kind === 'answer') {
          answers.push(message as (typeof answers)[number]);
          return true;
        }
        const { id, request } = message as { id: number; request: SessionRequest };
        requests.push({ root, request });
        setImmediate(() => {
          if (hosts.drop) child.emit('exit', null, 'SIGKILL');
          else child.emit('message', { kind: 'reply', id, ok: true, value: null });
        });
        return true;
      };
      children.set(root, child);
      links.attach(root, child as unknown as ChildProcess);
      const failure = hosts.fail;
      if (failure !== null) {
        await mkdir(join(root, 'supervisor'), { recursive: true });
        await writeFile(
          join(root, 'supervisor', 'failure.json'),
          JSON.stringify({ message: failure })
        );
        setImmediate(() => child.emit('exit', 1, null));
        return { created: true };
      }
      child.emit('message', { kind: 'ready' });
      return { created: true };
    },
    /**
     * The host at `root` says which session it runs, then asks its parent, as
     * its MCP server does for a tool call; answers what the watcher said.
     */
    ask: async (
      root: string,
      identity: { agentId: string; sessionId: string },
      ask:
        | { type: 'tools' }
        | { type: 'agent-secrets' }
        | { type: 'tool'; name: string; arguments: Record<string, unknown> }
    ) => {
      const child = children.get(root)!;
      child.emit('message', {
        kind: 'identity',
        identity: { ...identity, hostId: 'host', epoch: 'epoch' },
      });
      const id = nextAsk++;
      child.emit('message', { kind: 'ask', id, ask });
      await eventually(() => answers.some((answer) => answer.id === id));
      return answers.find((answer) => answer.id === id)!;
    },
    /** The host at `root` exits. */
    exit: (root: string) => children.get(root)?.emit('exit', 0, null),
    /** The host at `root` says whether it is in the middle of a turn. */
    busy: (root: string, busy: boolean) =>
      children.get(root)?.emit('message', {
        kind: 'busy',
        busy,
        reasons: busy ? [{ kind: 'turn_running', count: 1 }] : [],
      }),
    /** What the host at `root` was asked, in order. */
    to: (root: string) => requests.filter((entry) => entry.root === root).map((e) => e.request),
  };
  vi.mocked(ensureSharedProcess).mockImplementation(({ root }) => hosts.start(root));
  return hosts;
}

it.each(['claude', 'codex', 'opencode', 'antigravity', 'cursor', 'kiro', 'qwen', 'junie'])(
  'keeps %s room assignments across a crash before launch and duplicate delivery',
  async (provider) => {
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-test-'));
    roots.push(root);
    paths.root = root;
    const template = sharedConfigSchema.parse({
      session: {
        sessionId: 'watcher',
        agentId: randomUUID(),
        hostId: 'host',
        epoch: 'initial',
        provider,
        status: 'starting',
        connectivity: 'online',
        pendingRequestIds: [],
        capabilities: {
          input: 'queue',
          approvals: true,
          questions: true,
          interrupt: true,
          reset: false,
          compact: false,
          modelChange: false,
          attachmentMimeTypes: [],
        },
      },
      start: {
        provider,
        input: {
          sessionId: 'watcher',
          cwd: root,
          runtimeMode: 'approval-required',
          env: { TEST_SETTING: 'preserved', SWITCHDASH_SESSION_ID: 'watcher' },
          mcpServers: {},
        },
      },
      roomConnection: { connectionId: 'watcher' },
    });
    const event = { sequence: 7, roomId: 'room', messageId: 'message' };
    const opened = await AgentHostAssignments.open(root);
    const first = await opened.assign(template, event);
    await opened.handled(event.sequence);
    const restarted = await AgentHostAssignments.open(root);
    expect(restarted.cursor).toBe(7);
    // The same delivery served again is the session it was already given, not a
    // second one started to answer the same message.
    expect(await restarted.assign(template, event)).toEqual(first);
    expect(restarted.sessions()).toHaveLength(1);
    // Every session an agent has is reached over the one connection the
    // controller holds, so an assignment inherits it rather than minting one.
    expect(first.roomConnection).toEqual(template.roomConnection);
    // Nothing to claim from Switch: the controller's journal is the record.
    expect(first.grant).toBeUndefined();
    expect(first.start.input.env).toEqual({
      TEST_SETTING: 'preserved',
      SWITCHDASH_SESSION_ID: first.session.sessionId,
    });
    await expect(restarted.assign(template, { ...event, messageId: 'forged' })).rejects.toThrow(
      'identity'
    );
    const another = await restarted.assign(template, {
      ...event,
      sequence: 8,
      roomId: 'another',
      messageId: 'second',
    });
    expect(another.session.sessionId).not.toBe(first.session.sessionId);
    await restarted.handled(8);
    expect(restarted.cursor).toBe(8);
    expect(restarted.sessions()).toHaveLength(2);
  }
);

function template(root: string) {
  return sharedConfigSchema.parse({
    session: {
      sessionId: 'watcher',
      agentId: randomUUID(),
      hostId: 'host',
      epoch: 'initial',
      provider: 'codex',
      status: 'starting',
      connectivity: 'online',
      pendingRequestIds: [],
      capabilities: {
        input: 'queue',
        approvals: true,
        questions: true,
        interrupt: true,
        reset: false,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
    },
    start: {
      provider: 'codex',
      input: {
        sessionId: 'watcher',
        cwd: root,
        runtimeMode: 'approval-required',
        env: {},
        mcpServers: {},
      },
    },
    roomConnection: { connectionId: 'watcher' },
  });
}

function watchable(root: string) {
  const config = template(root);
  config.execution = {
    credentialsPath: join(root, 'credentials.json'),
    inheritEnv: [],
    mcpRuntime: 'runtime',
    codexConfig: '',
    skill: '',
    context: '',
  };
  return config;
}

/** A session of the same agent on disk, which the server can then be said to have holding a room. */
async function existing(
  root: string,
  config: ReturnType<typeof watchable>
): Promise<{ sessionId: string; sessionRoot: string }> {
  const saved = structuredClone(config);
  saved.session = { ...saved.session, sessionId: randomUUID() };
  const sessionRoot = join(root, saved.session.sessionId);
  await mkdir(sessionRoot, { recursive: true });
  await writeFile(join(sessionRoot, 'config.json'), JSON.stringify(saved));
  return { sessionId: saved.session.sessionId, sessionRoot };
}

/** Records in the controller's journal that `sessionId` serves `roomId`. */
async function assignTo(
  root: string,
  config: ReturnType<typeof watchable>,
  sequence: number,
  roomId: string,
  sessionId: string
): Promise<void> {
  const saved = structuredClone(config);
  saved.session = { ...saved.session, sessionId };
  saved.start.input.sessionId = sessionId;
  await writeFile(
    join(root, 'assignments.jsonl'),
    JSON.stringify({ sequence, roomId, messageId: `seed-${sequence}`, config: saved }) +
      '\n' +
      JSON.stringify({ handled: sequence }) +
      '\n',
    { flag: 'a' }
  );
}

it('stays down while a takeover marker says another client holds the connection', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-taken-over-'));
  roots.push(root);
  paths.root = root;
  await writeFlags(root, { enabled: true, spawn: true });
  const warning = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const { supervision } = sessionHosts();

  await recordTakenOver(root, {
    at: '2026-01-01T00:00:00.000Z',
    reason: 'another stream attached to this connection',
    connectionId: 'watcher',
  });
  // Returns instead of reading the credentials it would need to connect: the
  // watcher never gets as far as reopening the connection it lost.
  await expect(
    runAgentHost(
      root,
      watchable(root),
      new AbortController().signal,
      supervision,
      new WatcherControl(),
      openSwitchStream
    )
  ).resolves.toBeUndefined();
  expect(warning.mock.calls[0]?.[0]).toContain('stood down at 2026-01-01T00:00:00.000Z');

  // Cleared by the explicit restart, and the watcher tries to connect again —
  // failing here only because this test gave it no credentials to read.
  await clearTakenOver(root);
  await expect(
    runAgentHost(
      root,
      watchable(root),
      new AbortController().signal,
      supervision,
      new WatcherControl(),
      openSwitchStream
    )
  ).rejects.toThrow('credentials.json');
});

it.skipIf(process.platform === 'win32')(
  'keeps the session roots it creates, and their folder, to this user',
  async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-modes-'));
    roots.push(root);
    const sessions = join(root, 'sdk-sessions');
    paths.root = sessions;
    const config = template(root);
    const assignments = await AgentHostAssignments.open(root);
    const umask = process.umask(0o022);
    try {
      const assigned = await assignments.assign(config, {
        sequence: 1,
        roomId: 'room',
        messageId: 'one',
      });
      const warmed = await assignments.warm(config, 'other');
      expect((await stat(sessions)).mode & 0o777).toBe(0o700);
      for (const session of [assigned, warmed])
        expect((await stat(join(sessions, session.session.sessionId))).mode & 0o777).toBe(0o700);
    } finally {
      process.umask(umask);
    }
  }
);

it('asks again for an event it assigned but died before routing', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-unrouted-'));
  roots.push(root);
  paths.root = root;
  const config = template(root);
  const assignments = await AgentHostAssignments.open(root);
  const routed = await assignments.assign(config, {
    sequence: 4,
    roomId: 'room',
    messageId: 'four',
  });
  await assignments.handled(4);
  // Assigned, and then the watcher dies before the session is handed the event.
  const unrouted = await assignments.assign(config, {
    sequence: 6,
    roomId: 'other',
    messageId: 'six',
  });

  const restarted = await AgentHostAssignments.open(root);
  expect(restarted.cursor).toBe(4);
  // Redelivery finds the same session, so the event is routed where it was
  // always going rather than to a second one.
  expect(
    await restarted.assign(config, { sequence: 6, roomId: 'other', messageId: 'six' })
  ).toEqual(unrouted);
  await restarted.handled(6);
  expect(restarted.cursor).toBe(6);
  expect(restarted.sessions().map((entry) => entry.session.sessionId)).toEqual([
    routed.session.sessionId,
    unrouted.session.sessionId,
  ]);
});

it('resumes a journal written before routing was recorded at its last complete event', async () => {
  // Every assignment in an existing journal is unrouted by this reading, and
  // taking that literally would reopen at the start of the stream — one silent
  // missed session per agent on the upgrade meant to make delivery stronger.
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-legacy-'));
  roots.push(root);
  paths.root = root;
  const config = template(root);
  const older = await AgentHostAssignments.open(root);
  for (const [sequence, roomId] of [
    [4, 'room'],
    [6, 'other'],
    [7, 'third'],
  ] as const)
    await older.assign(config, { sequence, roomId, messageId: `m${sequence}` });

  // Six, because the watcher only assigns the next event once the one before it
  // has been routed — so only the last record is still owed.
  expect((await AgentHostAssignments.open(root)).cursor).toBe(6);
});

it('resumes at the server head after its numbering restarts', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-restart-'));
  roots.push(root);
  paths.root = root;
  const config = template(root);
  const assignments = await AgentHostAssignments.open(root);
  const before = await assignments.assign(config, {
    sequence: 13,
    roomId: 'room',
    messageId: 'before',
  });
  await assignments.handled(13);
  expect(assignments.cursor).toBe(13);

  await assignments.restart();

  // A saved position from the old numbering would be asked for again on every
  // reconnect, so the watcher must forget it rather than stall behind head.
  expect(assignments.cursor).toBe(0);
  const reloaded = await AgentHostAssignments.open(root);
  expect(reloaded.cursor).toBe(0);

  // Low sequence numbers are fresh events now, not duplicates of old ones.
  const after = await reloaded.assign(config, { sequence: 2, roomId: 'other', messageId: 'after' });
  expect(after.session.sessionId).not.toBe(before.session.sessionId);
  await reloaded.handled(2);
  expect(reloaded.cursor).toBe(2);
  expect(reloaded.sessions().map((entry) => entry.session.sessionId)).toEqual([
    before.session.sessionId,
    after.session.sessionId,
  ]);
});

async function writeFlags(root: string, flags: { enabled: boolean; spawn: boolean }) {
  const temporary = join(root, 'watch.json.tmp');
  await writeFile(temporary, JSON.stringify(flags));
  await replaceFile(temporary, join(root, 'watch.json'));
}

async function spawning(root: string) {
  const config = watchable(root);
  await writeFlags(root, { enabled: true, spawn: true });
  await writeFile(join(root, 'config.json'), JSON.stringify(config));
  await writeFile(
    join(root, 'credentials.json'),
    JSON.stringify({
      env: {
        SWITCH_API_ENDPOINT: 'http://127.0.0.1/agent',
        SWITCH_API_TOKEN: 'placeholder-token',
        SWITCH_AGENT_ID: config.session.agentId,
      },
    })
  );
  return config;
}

async function stopSpawning(root: string) {
  await writeFlags(root, { enabled: true, spawn: false });
}

/** Polls: what is waited on crosses a file watch or a queue, not a call. */
/** Up to 10 s: the watcher sees a rewritten file through fs events, which a loaded machine delivers late. */
async function eventually(reached: () => boolean | Promise<boolean>): Promise<void> {
  for (let attempt = 0; attempt < 2000; attempt++) {
    if (await reached()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error('The watcher never reached the state this test was waiting for.');
}

/** Whether every event the watcher parked has been taken by its session. */
async function settled(root: string): Promise<boolean> {
  return (await AgentHostAssignments.open(root)).pending().length === 0;
}

const addressed = (sequence: number, roomId: string): AgentBridgeEvent => ({
  type: 'message',
  room_id: roomId,
  sequence,
  payload: {
    addressed: true,
    sender: '@owner:example.test',
    sender_name: 'Owner',
    message_id: `message-${sequence}`,
    body: 'Run the check',
    timestamp: sequence,
  },
});

/** The same event, as asked in a thread. */
const threaded = (event: AgentBridgeEvent, threadId: string): AgentBridgeEvent => ({
  ...event,
  payload: { ...event.payload, thread_id: threadId } as AgentBridgeEvent['payload'],
});

it('starts no saved session at startup; each waits until it is needed', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-lazy-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const saved = structuredClone(config);
  saved.session = { ...saved.session, sessionId: randomUUID() };
  await writeFile(
    join(root, 'assignments.jsonl'),
    JSON.stringify({ sequence: 1, roomId: 'room', messageId: 'first', config: saved }) +
      '\n' +
      JSON.stringify({ handled: 1 }) +
      '\n'
  );
  const { supervision } = sessionHosts();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(ensureSharedProcess).not.toHaveBeenCalled();
  } finally {
    abort.abort();
    await run;
  }
});

it('leaves an event queued behind earlier work unstarted once spawning is turned off', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-queued-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const started: string[] = [];
  let admit: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    admit = resolve;
  });
  const hosts = sessionHosts();
  const { supervision } = hosts;
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: launched }) => {
      started.push(launched.session.sessionId);
      if (started.length === 1) await held;
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    const stream = streams[0]!;
    void stream.onEvent!(addressed(1, 'room'));
    await eventually(() => started.length >= 1);

    // Admitted while spawning was on, and still waiting on the session before
    // it when the setting changes.
    const queued = stream.onEvent!(addressed(2, 'other'));
    await stopSpawning(root);
    await eventually(() => declarations.includes(false));
    admit();
    await queued;
  } finally {
    // A failed assertion must not leave the directory watch open behind it: the
    // next test then opens its own and the file handles run out.
    admit();
    abort.abort();
    await run;
  }

  const journal = await AgentHostAssignments.open(root);
  const sessions = journal.sessions().map((assigned) => assigned.session.sessionId);
  expect(sessions).toHaveLength(2);
  expect(started).toEqual([sessions[0]]);
});

it('gives one room one session however close together its first messages arrive', async () => {
  // Two people addressing a quiet room at once must not each get a session of
  // their own: the second would answer from a context the first never had.
  // The first starts the room's session and the second is routed to it.
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-concurrent-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const started: string[] = [];
  const hosts = sessionHosts();
  const { supervision } = hosts;
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: launched }) => {
      started.push(launched.session.sessionId);
      return hosts.start(sessionRoot);
    }
  );
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await Promise.all([
      streams[0]!.onEvent!(addressed(1, 'room')),
      streams[0]!.onEvent!(addressed(2, 'room')),
    ]);
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }

  const journal = await AgentHostAssignments.open(root);
  expect(journal.sessions()).toHaveLength(1);
  expect(new Set(started).size).toBe(1);
  expect(journal.pending()).toEqual([]);
  expect(
    hosts
      .to(join(root, journal.sessions()[0]!.session.sessionId))
      .map((request) => request.type === 'room' && request.handoff.messageId)
  ).toEqual(['message-1', 'message-2']);
});

it('routes a room that has a session to that session, and starts no other', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-owner-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const owner = await existing(root, config);
  await assignTo(root, config, 1, 'room', owner.sessionId);
  const hosts = sessionHosts();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }

  expect(hosts.to(owner.sessionRoot)).toMatchObject([
    {
      type: 'room',
      handoff: {
        sequence: 2,
        roomId: 'room',
        messageId: 'message-2',
        event: { type: 'message', payload: { body: 'Run the check' } },
      },
    },
  ]);
  // Only the room's own session was ever started.
  expect(
    new Set(
      vi.mocked(ensureSharedProcess).mock.calls.map((call) => call[0].config.session.sessionId)
    )
  ).toEqual(new Set([owner.sessionId]));
  const journal = await AgentHostAssignments.open(root);
  expect(journal.sessions()).toHaveLength(1);
  // Recorded as taken, so a watcher restarted here reopens past it rather than
  // handing the same event over again.
  expect(journal.cursor).toBe(2);
});

it('routes to the session Console moved the room to, and tells Switch where every session is', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-placed-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const placed = await existing(root, config);
  const hosts = sessionHosts();
  const control = new WatcherControl();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    expect(await control.place(placed.sessionId, 'room')).toEqual({
      sessionId: placed.sessionId,
      roomId: 'room',
      previous: null,
      displaced: null,
    });
    expect(published.at(-1)).toEqual({ [placed.sessionId]: 'room' });
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => settled(root));
    // Stated again whenever the stream (re)connects: Switch keeps it in memory only.
    const before = published.length;
    streams[0]!.onConnected!();
    await eventually(() => published.length === before + 1);
    expect(published.at(-1)).toEqual({ [placed.sessionId]: 'room' });
  } finally {
    abort.abort();
    await run;
  }

  expect(hosts.to(placed.sessionRoot)).toMatchObject([
    { type: 'room', handoff: { sequence: 1, roomId: 'room', messageId: 'message-1' } },
  ]);
  // The room was served without the watcher minting a session for it.
  expect((await AgentHostAssignments.open(root)).sessions()).toEqual([]);
  // And a watcher started again routes where this one did.
  expect(JSON.parse(await readFile(join(root, 'placements.json'), 'utf8'))).toEqual({
    placements: { [placed.sessionId]: 'room' },
  });
});

/** A message nobody asked the agent, passed to it while it works in the room. */
const passedAsContext = (sequence: number, roomId: string): AgentBridgeEvent => ({
  type: 'message',
  room_id: roomId,
  sequence,
  payload: {
    addressed: false,
    context: true,
    sender: '@someone:example.test',
    sender_name: 'Someone',
    message_id: `context-${sequence}`,
    body: 'The deploy moved to Friday',
    timestamp: sequence,
  },
});

const roomContext = {
  messages: [
    {
      id: '$earlier',
      thread_id: null,
      sender: '@someone:example.test',
      sender_name: 'Someone',
      body: 'Settled in another topic',
      timestamp: 0,
      attachments: [],
    },
  ],
  earlier: 0,
  reason: null,
};

it('passes a room message as context to the busy session attending the room, and starts nothing for it', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-context-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const placed = await existing(root, config);
  const hosts = sessionHosts();
  const control = new WatcherControl();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await control.place(placed.sessionId, 'room');
    // Nothing runs the room's session yet: the message waits for nobody.
    await streams[0]!.onEvent!(passedAsContext(1, 'room'));
    await streams[0]!.onEvent!({ ...addressed(2, 'room'), room_context: roomContext });
    await eventually(() => settled(root));
    hosts.busy(placed.sessionRoot, true);
    await streams[0]!.onEvent!(passedAsContext(3, 'room'));
    // A room no session attends: nothing is started for it.
    await streams[0]!.onEvent!(passedAsContext(4, 'other'));
    hosts.busy(placed.sessionRoot, false);
    await streams[0]!.onEvent!(passedAsContext(5, 'room'));
  } finally {
    abort.abort();
    await run;
  }

  expect(hosts.to(placed.sessionRoot)).toMatchObject([
    {
      type: 'room',
      handoff: { sequence: 2, messageId: 'message-2', event: { room_context: roomContext } },
    },
    {
      type: 'context',
      roomId: 'room',
      event: { type: 'message', payload: { context: true, message_id: 'context-3' } },
    },
  ]);
  expect(
    new Set(
      vi.mocked(ensureSharedProcess).mock.calls.map((call) => call[0].config.session.sessionId)
    )
  ).toEqual(new Set([placed.sessionId]));
  expect((await AgentHostAssignments.open(root)).sessions()).toEqual([]);
});

it('warms a room once: starts its session unasked, and the first message goes to it', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-warm-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  const control = new WatcherControl();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  let warmed: string | null = null;
  try {
    await eventually(() => streams.length === 1);
    warmed = await control.warm('room');
    expect(warmed).not.toBeNull();
    expect(published.at(-1)).toEqual({ [warmed!]: 'room' });
    expect(await control.warm('room')).toBe(warmed);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }

  expect(
    new Set(
      vi.mocked(ensureSharedProcess).mock.calls.map((call) => call[0].config.session.sessionId)
    )
  ).toEqual(new Set([warmed]));
  expect(hosts.to(join(root, warmed!))).toMatchObject([
    { type: 'room', handoff: { sequence: 1, roomId: 'room', messageId: 'message-1' } },
  ]);
  const journal = await AgentHostAssignments.open(root);
  expect(journal.sessions().map((each) => each.session.sessionId)).toEqual([warmed]);
  expect(journal.cursor).toBe(1);
  await expect(control.warm('room')).rejects.toThrow('not running');
});

it('warms nothing while the agent may not start sessions', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-warm-off-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  await stopSpawning(root);
  const hosts = sessionHosts();
  const control = new WatcherControl();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    expect(await control.warm('room')).toBeNull();
  } finally {
    abort.abort();
    await run;
  }
  expect(vi.mocked(ensureSharedProcess)).not.toHaveBeenCalled();
  expect((await AgentHostAssignments.open(root)).sessions()).toEqual([]);
});

it('puts a move Console asked for back when Switch refuses it', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-place-refused-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const first = await existing(root, config);
  const second = await existing(root, config);
  const hosts = sessionHosts();
  const control = new WatcherControl();
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await control.place(first.sessionId, 'room');
    placementsRefusal.error = new Error('HTTP 403: not a member');
    await expect(control.place(second.sessionId, 'room')).rejects.toThrow('not a member');
    placementsRefusal.error = null;
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => settled(root));
    await expect(control.place(randomUUID(), 'room')).rejects.toThrow('not one of this agent');
  } finally {
    abort.abort();
    await run;
  }
  expect(hosts.to(first.sessionRoot)).toMatchObject([{ type: 'room' }]);
  expect(hosts.to(second.sessionRoot)).toEqual([]);
  await expect(control.place(first.sessionId, 'room')).rejects.toThrow('not running');
});

/** A Switch answering the operation list and `connect_to_room`, refusing when told to. */
function switchOps(refuse: { connect: boolean }) {
  const calls: { path: string; headers: Record<string, string>; body: unknown }[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit = {}) => {
    const path = new URL(url).pathname;
    calls.push({
      path,
      headers: (init.headers ?? {}) as Record<string, string>,
      body: typeof init.body === 'string' ? JSON.parse(init.body) : null,
    });
    if (path.endsWith('/ops'))
      return Response.json({
        operations: {
          connect_to_room: { description: 'Connect.', input_schema: { type: 'object' } },
          post_message: { description: 'Post.', input_schema: { type: 'object' } },
        },
      });
    if (path.endsWith('/ops/connect_to_room'))
      return refuse.connect
        ? new Response('not a member of that room', { status: 403 })
        : Response.json({ result: { room_id: 'room', warning: null } });
    return Response.json({ result: 'posted' });
  });
  return calls;
}

it('answers its sessions’ tool calls as the calling session, placing the room it connects to', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-tools-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const earlier = await existing(root, config);
  const caller = await existing(root, config);
  await assignTo(root, config, 1, 'room', earlier.sessionId);
  const hosts = sessionHosts();
  await hosts.start(caller.sessionRoot);
  const refuse = { connect: false };
  const calls = switchOps(refuse);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const identity = { agentId: config.session.agentId, sessionId: caller.sessionId };

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    const tools = await hosts.ask(caller.sessionRoot, identity, { type: 'tools' });
    expect((tools.value as { name: string }[]).map((tool) => tool.name)).toEqual([
      'connect_to_room',
      'post_message',
      'download_attachment',
      'send_attachment',
    ]);

    // Refused by Switch: the room stays with the session that had it.
    refuse.connect = true;
    const refused = await hosts.ask(caller.sessionRoot, identity, {
      type: 'tool',
      name: 'connect_to_room',
      arguments: { room_id: 'room' },
    });
    expect(refused.value).toMatchObject({ isError: true });
    expect(published).toEqual([]);

    refuse.connect = false;
    const connected = await hosts.ask(caller.sessionRoot, identity, {
      type: 'tool',
      name: 'connect_to_room',
      arguments: { room_id: 'room' },
    });
    const result = connected.value as {
      content: { text: string }[];
      structuredContent: { warning: string };
    };
    // The session it took the room from is named, in words the agent can pass on.
    expect(result.structuredContent.warning).toContain(earlier.sessionId);
    expect(result.content.at(-1)!.text).toContain('no longer receives the room');
    expect(published.at(-1)).toEqual({ [caller.sessionId]: 'room' });

    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  const connect = calls.filter((call) => call.path.endsWith('/ops/connect_to_room')).at(-1)!;
  expect(connect.headers).toMatchObject({
    Authorization: 'Bearer placeholder-token',
    'X-Switch-Connection-Id': 'watcher',
    'X-Switch-Session-Id': caller.sessionId,
    'X-Switch-Session-Host-Id': 'host',
    'X-Switch-Session-Epoch': 'epoch',
  });
  expect(hosts.to(caller.sessionRoot)).toMatchObject([
    { type: 'room', handoff: { messageId: 'message-2' } },
  ]);
  expect(hosts.to(earlier.sessionRoot)).toEqual([]);
});

it('forgets a room another connection took over, and a session that was stopped', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-released-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  await stopSpawning(root);
  const taken = await existing(root, config);
  const stopping = await existing(root, config);
  await assignTo(root, config, 1, 'room', taken.sessionId);
  await assignTo(root, config, 2, 'other', stopping.sessionId);
  const hosts = sessionHosts();
  await hosts.start(stopping.sessionRoot);
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onRoomReleased!({ roomId: 'room', sessionId: taken.sessionId });
    expect(published.at(-1)).toEqual({ [stopping.sessionId]: 'other' });

    // With nothing placed there and starting sessions off, the room's message waits.
    await streams[0]!.onEvent!(addressed(3, 'room'));
    expect((await AgentHostAssignments.open(root)).pending()).toMatchObject([
      { roomId: 'room', messageId: 'message-3' },
    ]);
    expect(hosts.to(taken.sessionRoot)).toEqual([]);

    // A session that exits having been stopped gives its room up.
    await hosts
      .ask(
        stopping.sessionRoot,
        { agentId: config.session.agentId, sessionId: stopping.sessionId },
        { type: 'tools' }
      )
      .catch(() => null);
    await writeFile(
      join(stopping.sessionRoot, 'inbox.jsonl'),
      JSON.stringify({ type: 'stopped' }) + '\n'
    );
    hosts.exit(stopping.sessionRoot);
    await eventually(
      () => published.at(-1) !== undefined && Object.keys(published.at(-1)!).length === 0
    );
  } finally {
    abort.abort();
    await run;
  }
  expect(JSON.parse(await readFile(join(root, 'placements.json'), 'utf8'))).toEqual({
    placements: {},
  });
});

it('still owes an event its session never acknowledged', async () => {
  // The watcher's journal is the only copy of the event once the stream has
  // moved past it. Releasing it before the host has taken it would step the
  // watcher over it on restart, and nothing would be holding it.
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-unacknowledged-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const assignments = await AgentHostAssignments.open(root);
  const assigned = await assignments.assign(config, {
    sequence: 1,
    roomId: 'room',
    messageId: 'first',
  });
  await assignments.handled(1);
  const sessionRoot = join(root, assigned.session.sessionId);
  const hosts = sessionHosts();
  // Every host stops before it answers.
  hosts.drop = true;
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => hosts.to(sessionRoot).length >= 1);
    await eventually(() =>
      warn.mock.calls.some((call) => String(call[0]).includes('did not take message message-2'))
    );
  } finally {
    abort.abort();
    await run;
  }

  const journal = await AgentHostAssignments.open(root);
  expect(journal.pending()).toMatchObject([
    { sequence: 2, roomId: 'room', messageId: 'message-2', event: { type: 'message' } },
  ]);
  expect(journal.cursor).toBe(1);
});

it('restarts only the live sessions of this agent left on a superseded build', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-superseded-'));
  roots.push(root);
  paths.root = root;
  const agentId = randomUUID();
  const save = async (name: string, sessionId: string, owner: string) => {
    const config = template(root);
    config.session = { ...config.session, sessionId, agentId: owner };
    config.start.input.sessionId = sessionId;
    // What a config saved before the agent had one inbound connection looks
    // like: the session's own, which it stops opening once it is restarted
    // from this build.
    config.roomConnection = { connectionId: `own-${sessionId}` };
    await mkdir(join(root, name), { recursive: true });
    await writeFile(join(root, name, 'config.json'), JSON.stringify(config));
    return join(root, name);
  };
  const superseded = await save('superseded', 'superseded-session', agentId);
  const current = await save('current', 'current-session', agentId);
  const other = await save('other', 'other-session', randomUUID());
  await save('idle', 'idle-session', agentId);
  supervisors.set(superseded, { build: '/host/shared-host-old.mjs' });
  supervisors.set(current, { build: '/host/shared-host-new.mjs' });
  supervisors.set(other, { build: '/host/shared-host-old.mjs' });

  const newer: Supervision = {
    build: '/host/shared-host-new.mjs',
    start: vi.fn(),
    stop: vi.fn(),
    links: null,
  };
  await stopSupersededSessions(await supersededSessions(agentId, newer), newer);

  // Stopped, and left to start under this build when it is next needed.
  expect(vi.mocked(newer.stop).mock.calls.map(([root]) => root)).toEqual([superseded]);
  expect(ensureSharedProcess).not.toHaveBeenCalled();
});

// The sweep reads every session on the machine and only then asks whether each
// one belongs to this agent, so a directory left by an older build — naming a
// provider that no longer exists — used to abort the call and take auto-start
// down for an agent that had nothing to do with it.
it('steps over a neighbour whose saved config no longer parses', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-stale-'));
  roots.push(root);
  paths.root = root;
  supervisors.clear();
  vi.mocked(ensureSharedProcess).mockClear();
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const agentId = randomUUID();

  // A provider this build has never heard of: exactly what `fde4e217` left on
  // disk for anyone who had a gemini/droid/amp agent before it was removed.
  const stale = template(root);
  stale.session = { ...stale.session, sessionId: 'stale-session', agentId: randomUUID() };
  await mkdir(join(root, 'stale'), { recursive: true });
  await writeFile(
    join(root, 'stale', 'config.json'),
    JSON.stringify({ ...stale, start: { ...stale.start, provider: 'gemini' } })
  );
  // And one that is not even JSON, which must not be fatal either.
  await mkdir(join(root, 'corrupt'), { recursive: true });
  await writeFile(join(root, 'corrupt', 'config.json'), '{ truncated');

  const mine = template(root);
  mine.session = { ...mine.session, sessionId: 'my-session', agentId };
  mine.start.input.sessionId = 'my-session';
  await mkdir(join(root, 'mine'), { recursive: true });
  await writeFile(join(root, 'mine', 'config.json'), JSON.stringify(mine));
  supervisors.set(join(root, 'mine'), { build: '/host/shared-host-old.mjs' });

  const newer = { build: '/host/shared-host-new.mjs', start: vi.fn(), stop: vi.fn(), links: null };
  await expect(
    stopSupersededSessions(await supersededSessions(agentId, newer), newer)
  ).resolves.toBeUndefined();

  // This agent's own session is still picked up, which is the whole point.
  expect(newer.stop.mock.calls.map(([stopped]) => stopped)).toEqual([join(root, 'mine')]);
  // Skipped, but never in silence.
  expect(warn.mock.calls.map(String).join('\n')).toContain('stale');
  warn.mockRestore();
});

it('hands a session it has just created the event that created it', async () => {
  // Nothing else carries that message: the session has no connection of its
  // own, and it is being started precisely because somebody addressed the room.
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-first-event-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  const started: { sessionId: string; parked: unknown[] }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: launched }) => {
      // Parked in the watcher's journal before the session is started, so a
      // watcher that dies here still has the event to hand over.
      started.push({
        sessionId: launched.session.sessionId,
        parked: (await AgentHostAssignments.open(root)).pending(),
      });
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }

  const [assigned] = (await AgentHostAssignments.open(root)).sessions();
  expect(started.map((entry) => entry.sessionId)).toEqual([assigned!.session.sessionId]);
  expect(started[0]!.parked).toMatchObject([
    { sequence: 1, roomId: 'room', messageId: 'message-1' },
  ]);
  // Started because the room addressed the agent, which its host reports.
  expect(vi.mocked(ensureSharedProcess).mock.calls[0]![0].startSource).toBe('room');
  expect(hosts.to(join(root, assigned!.session.sessionId))).toMatchObject([
    {
      type: 'room',
      handoff: {
        sequence: 1,
        roomId: 'room',
        messageId: 'message-1',
        event: { type: 'message', payload: { message_id: 'message-1' } },
      },
    },
  ]);
});

it('tells the room it is starting a session when its stream leaves that to it, before handing the message over', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-starting-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  vi.mocked(ensureSharedProcess).mockImplementation(async ({ root: sessionRoot }) =>
    hosts.start(sessionRoot)
  );
  const calls = switchOperations({ owner: 'ada' });
  const opened: SwitchEventStreamDeps[] = [];
  const controllerStream: OpenAgentStream = (deps) => {
    opened.push(deps);
    return {
      announcesSessionStarts: true,
      placementsNameCallRooms: true,
      start: () => {},
      setSpawnCapable: () => {},
      replacePlacements: async (placements) => {
        published.push(structuredClone(placements));
        return { refusedRooms: [] };
      },
    };
  };

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    controllerStream
  );
  try {
    await eventually(() => opened.length === 1);
    await opened[0]!.onEvent(threaded(addressed(1, 'room'), 'thread-1'));
    await eventually(() => settled(root));
    // A second message for the room it now has a session in says nothing.
    await opened[0]!.onEvent(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }

  const [assigned] = (await AgentHostAssignments.open(root)).sessions();
  const notices = calls.filter((call) => call.name === 'post_message');
  expect(notices).toEqual([
    {
      name: 'post_message',
      body: { body: SESSION_STARTING_MESSAGE, thread_id: 'thread-1' },
      session: assigned!.session.sessionId,
    },
  ]);
  expect(hosts.to(join(root, assigned!.session.sessionId))).toHaveLength(2);
});

it('leaves telling the room to Switch on its own connection', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-not-starting-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  vi.mocked(ensureSharedProcess).mockImplementation(async ({ root: sessionRoot }) =>
    hosts.start(sessionRoot)
  );
  const calls = switchOperations({ owner: 'ada' });
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  expect(calls.filter((call) => call.name === 'post_message')).toEqual([]);
});

it('holds a room nothing can take while starting sessions is off, and delivers once it is on', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-held-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  await stopSpawning(root);
  const { supervision } = sessionHosts();
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    expect((await AgentHostAssignments.open(root)).pending()).toMatchObject([
      { sequence: 1, roomId: 'room', messageId: 'message-1', spawning: false },
    ]);
    expect(ensureSharedProcess).not.toHaveBeenCalled();

    await writeFlags(root, { enabled: true, spawn: true });
    await eventually(() => vi.mocked(ensureSharedProcess).mock.calls.length >= 1);
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  const journal = await AgentHostAssignments.open(root);
  expect(journal.pending()).toEqual([]);
  expect(journal.sessions()).toHaveLength(1);
});

it('keeps a held event, content and all, across a controller restart', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-held-restart-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  await stopSpawning(root);
  const hosts = sessionHosts();
  const { supervision } = hosts;
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const first = new AbortController();
  const running = runAgentHost(
    root,
    config,
    first.signal,
    supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
  } finally {
    first.abort();
    await running;
  }

  await writeFlags(root, { enabled: true, spawn: true });
  const second = new AbortController();
  const restarted = runAgentHost(
    root,
    config,
    second.signal,
    supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => hosts.requests.length >= 1);
    await eventually(() => settled(root));
  } finally {
    second.abort();
    await restarted;
  }
  const [assigned] = (await AgentHostAssignments.open(root)).sessions();
  expect(hosts.to(join(root, assigned!.session.sessionId))).toMatchObject([
    {
      type: 'room',
      handoff: { messageId: 'message-1', event: { payload: { body: 'Run the check' } } },
    },
  ]);
});

it('starts the session serving a room again when its host has gone, instead of a second one', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-revive-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const owner = await existing(root, config);
  await assignTo(root, config, 1, 'room', owner.sessionId);
  const started: string[] = [];
  const hosts = sessionHosts();
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: launched }) => {
      started.push(launched.session.sessionId);
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    started.length = 0;
    hosts.exit(owner.sessionRoot);
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  expect(started).toEqual([owner.sessionId]);
  expect(hosts.to(owner.sessionRoot)).toMatchObject([
    { type: 'room', handoff: { messageId: 'message-2' } },
  ]);
  expect((await AgentHostAssignments.open(root)).sessions()).toHaveLength(1);
});

it("runs a session with its agent's skills and its room's, named by digest and never the index", () => {
  const root = '/state';
  const template = watchable(root);
  const digest = (n: number) => String(n).repeat(64);
  template.execution!.skillIndex = {
    skills: [
      { name: 'runbook', digest: digest(1) },
      { name: 'deploy', digest: digest(2) },
      { name: 'runbook', digest: digest(3) },
    ],
    own: [0],
    rooms: { 'room-ops': [1, 2] },
  };
  const saved = watchable(root);
  saved.session = { ...saved.session, agentId: template.session.agentId, sessionId: 's' };
  saved.start.input.sessionId = 's';

  const inRoom = withDefinitionOf(saved, template, 'room-ops');
  const elsewhere = withDefinitionOf(saved, template, 'room-other');

  // The agent's own first; a room skill of a name already taken is left out.
  expect(inRoom.execution!.skillRefs).toEqual([
    { name: 'runbook', digest: digest(1) },
    { name: 'deploy', digest: digest(2) },
  ]);
  expect(elsewhere.execution!.skillRefs).toEqual([{ name: 'runbook', digest: digest(1) }]);
  expect(inRoom.execution).not.toHaveProperty('skillIndex');
  expect(inRoom.execution).not.toHaveProperty('skills');
  expect(definitionChanged(inRoom, template, 'room-ops')).toBe(false);
  // Only the session whose room's list changed has a new definition.
  template.execution!.skillIndex.rooms!['room-ops'] = [1];
  expect(definitionChanged(inRoom, template, 'room-ops')).toBe(false);
  template.execution!.skillIndex.skills[1] = { name: 'deploy', digest: digest(4) };
  expect(definitionChanged(inRoom, template, 'room-ops')).toBe(true);
  expect(definitionChanged(elsewhere, template, 'room-other')).toBe(false);
});

it('keeps a saved session whose skills live beside its config in step with its template', async () => {
  const sessions = await mkdtemp(join(tmpdir(), 'saved-skills-'));
  try {
    const template = watchable('/state');
    const digest = (n: number) => String(n).repeat(64);
    template.execution!.skillIndex = {
      skills: [{ name: 'runbook', digest: digest(1) }],
      own: [0],
    };
    const fresh = watchable('/state');
    fresh.session = { ...fresh.session, agentId: template.session.agentId, sessionId: 's' };
    fresh.start.input.sessionId = 's';
    const config = withDefinitionOf(fresh, template, null);
    const root = join(sessions, 's');
    await mkdir(root, { recursive: true });
    // As `launch` writes it: the config, and its skills beside it.
    const { config: onDisk, skills } = splitSkillIndex(config);
    await writeSkillIndexFile(root, skills);
    await writeFile(join(root, 'config.json'), JSON.stringify(onDisk));
    // Written with its skills beside it and read back the same: nothing to redo.
    const saved = await sessionConfigAt(root);
    expect(definitionChanged(saved!, template, null)).toBe(false);
    // A skill that did change is still seen.
    template.execution!.skillIndex.skills[0] = { name: 'runbook', digest: digest(2) };
    expect(definitionChanged(saved!, template, null)).toBe(true);
  } finally {
    await rm(sessions, { recursive: true, force: true });
  }
});

it("runs a session in a room where its agent has settings of its own under that room's definition", () => {
  const root = '/state';
  const template = watchable(root);
  template.start.input.model = { id: 'fable' };
  template.execution!.context = 'Be brief.';
  template.execution!.instructions = 'Be brief.';
  template.rooms = {
    'room-opus': {
      model: { id: 'opus', options: { effort: 'high' } },
      codexConfig: '',
      skill: template.execution!.skill,
      context: 'Be brief.\n\nIn this room: review carefully.',
      instructions: 'Be brief.\n\nIn this room: review carefully.',
    },
  };
  const saved = watchable(root);
  saved.session = {
    ...saved.session,
    agentId: template.session.agentId,
    sessionId: 'room-session',
  };
  saved.start.input.sessionId = 'room-session';

  const inRoom = withDefinitionOf(saved, template, 'room-opus');
  const elsewhere = withDefinitionOf(saved, template, 'room-other');

  expect(inRoom.start.input.model).toEqual({ id: 'opus', options: { effort: 'high' } });
  expect(inRoom.execution!.instructions).toBe('Be brief.\n\nIn this room: review carefully.');
  expect(elsewhere.start.input.model).toEqual({ id: 'fable' });
  expect(elsewhere.execution!.instructions).toBe('Be brief.');
  // A session never carries the rooms map, and is in step once refreshed.
  expect(inRoom).not.toHaveProperty('rooms');
  expect(definitionChanged(inRoom, template, 'room-opus')).toBe(false);
  // The room's settings changing is a new definition for that room's session only.
  template.rooms['room-opus']!.model = { id: 'sonnet' };
  expect(definitionChanged(inRoom, template, 'room-opus')).toBe(true);
  expect(definitionChanged(elsewhere, template, 'room-other')).toBe(false);
  // Its settings removed, the room's session goes back to the agent's own.
  delete template.rooms;
  expect(withDefinitionOf(inRoom, template, 'room-opus').start.input.model).toEqual({
    id: 'fable',
  });
});

it('takes the model, approval mode, instructions and advanced configuration from the template', () => {
  const root = '/state';
  const edited = watchable(root);
  edited.start.input.model = { id: 'claude-sonnet-4-6', options: { effort: 'high' } };
  edited.start.input.runtimeMode = 'full-access';
  edited.start.input.agentName = 'scout';
  edited.start.input.agentDefinition = {
    description: 'scout',
    prompt: 'Answer in one word.',
    permissionMode: 'plan',
  };
  edited.execution!.context = 'Answer in one word.';
  edited.execution!.codexConfig = 'model_verbosity = "low"\n';
  edited.execution!.defaultCodexSandbox = true;
  const saved = watchable(root);
  saved.session = { ...saved.session, agentId: edited.session.agentId, sessionId: 'room-session' };
  saved.start.input.sessionId = 'room-session';
  saved.start.input.model = { id: 'haiku' };
  saved.start.input.resume = { nativeSessionId: 'native' };

  const refreshed = withDefinitionOf(saved, edited, null);

  expect(definitionChanged(saved, edited, null)).toBe(true);
  expect(definitionChanged(refreshed, edited, null)).toBe(false);
  expect(refreshed.start.input).toMatchObject({
    sessionId: 'room-session',
    model: { id: 'claude-sonnet-4-6', options: { effort: 'high' } },
    runtimeMode: 'full-access',
    agentName: 'scout',
    agentDefinition: {
      description: 'scout',
      prompt: 'Answer in one word.',
      permissionMode: 'plan',
    },
    resume: { nativeSessionId: 'native' },
  });
  expect(refreshed.execution).toMatchObject({
    context: 'Answer in one word.',
    codexConfig: 'model_verbosity = "low"\n',
    defaultCodexSandbox: true,
  });
  expect(refreshed.session.sessionId).toBe('room-session');
  delete edited.start.input.model;
  delete edited.start.input.agentName;
  delete edited.start.input.agentDefinition;
  delete edited.execution!.defaultCodexSandbox;
  const cleared = withDefinitionOf(refreshed, edited, null);
  expect(cleared.execution).not.toHaveProperty('defaultCodexSandbox');
  expect(cleared.start.input.model).toBeUndefined();
  expect(cleared.start.input).not.toHaveProperty('agentName');
  expect(cleared.start.input).not.toHaveProperty('agentDefinition');
});

it('gives a session the provider login its agent signs in with now, keeping its own id', () => {
  const root = '/state';
  const controller = watchable(root);
  controller.start.input.env = { CURSOR_API_KEY: 'crsr_given', SWITCHDASH_SESSION_ID: 'watcher' };
  const saved = watchable(root);
  saved.session = {
    ...saved.session,
    agentId: controller.session.agentId,
    sessionId: 'room-session',
  };
  saved.start.input.env = { SWITCHDASH_SESSION_ID: 'room-session', CURSOR_API_KEY: 'crsr_old' };

  const refreshed = withDefinitionOf(saved, controller, null);

  expect(definitionChanged(saved, controller, null)).toBe(true);
  expect(refreshed.start.input.env).toEqual({
    CURSOR_API_KEY: 'crsr_given',
    SWITCHDASH_SESSION_ID: 'room-session',
  });
  delete controller.start.input.env.CURSOR_API_KEY;
  expect(withDefinitionOf(refreshed, controller, null).start.input.env).toEqual({
    SWITCHDASH_SESSION_ID: 'room-session',
  });
});

it('gives a session the credentials and binary of whoever runs its watcher now', () => {
  const root = '/state';
  const controller = watchable(root);
  controller.execution!.credentialsPath = '/data/agents/agent-1/credentials.json';
  controller.execution!.binaryPath = '/usr/local/bin/claude';
  const saved = watchable(root);
  saved.session = {
    ...saved.session,
    agentId: controller.session.agentId,
    sessionId: 'room-session',
  };
  saved.execution!.credentialsPath = '/work/agent/.switch/agents/agent.json';
  delete saved.execution!.binaryPath;

  const refreshed = withDefinitionOf(saved, controller, null);

  expect(definitionChanged(saved, controller, null)).toBe(true);
  expect(refreshed.execution).toMatchObject({
    credentialsPath: '/data/agents/agent-1/credentials.json',
    binaryPath: '/usr/local/bin/claude',
  });
});

it('brings a session onto its watcher template’s updated mcpServers and connectorMcpServers', () => {
  const root = '/state';
  const template = watchable(root);
  template.start.input.mcpServers = {
    switch_blender: {
      transport: 'http',
      url: 'http://127.0.0.1:2222/mcp',
      headers: { Authorization: 'Bearer NEW' },
    },
    switch_blender_guarded: {
      transport: 'http',
      url: 'http://127.0.0.1:2223/mcp',
      headers: { Authorization: 'Bearer NEW_GUARDED' },
    },
  };
  template.start.input.connectorMcpServers = ['switch_blender_guarded'];

  const saved = watchable(root);
  saved.session = {
    ...saved.session,
    agentId: template.session.agentId,
    sessionId: 'room-session',
  };
  saved.start.input.mcpServers = {
    switch_blender: {
      transport: 'http',
      url: 'http://127.0.0.1:1111/mcp',
      headers: { Authorization: 'Bearer OLD' },
    },
  };
  delete saved.start.input.connectorMcpServers;

  expect(definitionChanged(saved, template, null)).toBe(true);
  const refreshed = withDefinitionOf(saved, template, null);
  expect(refreshed.start.input.mcpServers).toEqual(template.start.input.mcpServers);
  expect(refreshed.start.input.connectorMcpServers).toEqual(['switch_blender_guarded']);
  expect(definitionChanged(refreshed, template, null)).toBe(false);
});

it('leaves a session that runs as a definition file on disk as the agent it runs as', () => {
  const root = '/state';
  const edited = watchable(root);
  edited.start.input.agentName = 'parent';
  edited.start.input.agentDefinition = { description: 'parent', prompt: 'Lead.' };
  const saved = watchable(root);
  saved.session = {
    ...saved.session,
    agentId: edited.session.agentId,
    sessionId: 'helper-session',
  };
  saved.execution!.agentDefinition = { name: 'helper', path: '.claude/agents/helper.md' };

  const refreshed = withDefinitionOf(saved, edited, null);

  expect(refreshed.start.input).not.toHaveProperty('agentName');
  expect(refreshed.start.input).not.toHaveProperty('agentDefinition');
  expect(refreshed.execution!.agentDefinition).toEqual({
    name: 'helper',
    path: '.claude/agents/helper.md',
  });
});

it('restarts a room’s session under its agent’s edited definition, resuming the same session', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-redefined-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const before = structuredClone(config);
  before.start.input.model = { id: 'haiku' };
  before.execution!.context = 'Old instructions.';
  config.start.input.model = { id: 'claude-sonnet-4-6' };
  config.execution!.context = 'New instructions.';
  await writeFile(join(root, 'config.json'), JSON.stringify(config));
  const stale = await existing(root, before);
  const current = await existing(root, config);
  await assignTo(root, before, 1, 'room', stale.sessionId);
  await assignTo(root, config, 2, 'elsewhere', current.sessionId);
  supervisors.set(stale.sessionRoot, { build: 'build' });
  supervisors.set(current.sessionRoot, { build: 'build' });
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  const stoppedRoots: string[] = [];
  hosts.supervision.stop = async (sessionRoot) => {
    stoppedRoots.push(sessionRoot);
    supervisors.delete(sessionRoot);
  };
  const launched: { sessionId: string; model: unknown; context: unknown }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: started }) => {
      launched.push({
        sessionId: started.session.sessionId,
        model: started.start.input.model,
        context: started.execution?.context,
      });
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(3, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  // Only the session saved under the earlier definition was stopped.
  expect(stoppedRoots).toEqual([stale.sessionRoot]);
  expect(warn.mock.calls.map(String).join('\n')).toContain('earlier definition');
  // Started again as the same session, under the current definition.
  expect(launched).toEqual([
    {
      sessionId: stale.sessionId,
      model: { id: 'claude-sonnet-4-6' },
      context: 'New instructions.',
    },
  ]);
  expect(hosts.to(stale.sessionRoot)).toMatchObject([
    { type: 'room', handoff: { messageId: 'message-3' } },
  ]);
});

it('brings live sessions in step with a rewritten definition, each once its turn has ended', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-live-redefined-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const working = await existing(root, config);
  const idle = await existing(root, config);
  await assignTo(root, config, 1, 'room', working.sessionId);
  await assignTo(root, config, 2, 'elsewhere', idle.sessionId);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  await hosts.start(working.sessionRoot);
  await hosts.start(idle.sessionRoot);
  hosts.busy(working.sessionRoot, true);
  hosts.busy(idle.sessionRoot, false);
  const restarted: { root: string; model: unknown; context: unknown; resuming: boolean }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: started, resuming }) => {
      restarted.push({
        root: sessionRoot,
        model: started.start.input.model,
        context: started.execution?.context,
        resuming,
      });
      await writeFile(join(sessionRoot, 'config.json'), JSON.stringify(started));
      return { created: false };
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    const edited = structuredClone(config);
    edited.start.input.model = { id: 'claude-sonnet-4-6' };
    edited.execution!.context = 'New instructions.';
    await writeFile(join(root, 'config.json.next'), JSON.stringify(edited));
    await replaceFile(join(root, 'config.json.next'), join(root, 'config.json'));
    await eventually(() => restarted.length === 1);
    // The session in the middle of a turn is left to finish it.
    expect(restarted).toEqual([
      {
        root: idle.sessionRoot,
        model: { id: 'claude-sonnet-4-6' },
        context: 'New instructions.',
        resuming: true,
      },
    ]);
    hosts.busy(working.sessionRoot, false);
    await eventually(() => restarted.length === 2);
    expect(restarted[1]).toMatchObject({
      root: working.sessionRoot,
      model: { id: 'claude-sonnet-4-6' },
      resuming: true,
    });
  } finally {
    abort.abort();
    await run;
  }
  expect(restarted).toHaveLength(2);
});

it('gives a room a new session where its agent works now, once the agent’s directory moved', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-moved-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const before = structuredClone(config);
  before.start.input.cwd = join(root, 'where-it-was');
  const stale = await existing(root, before);
  await assignTo(root, before, 1, 'room', stale.sessionId);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  const stoppedRoots: string[] = [];
  hosts.supervision.stop = async (sessionRoot) => void stoppedRoots.push(sessionRoot);
  const launched: { sessionId: string; cwd: string }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: started }) => {
      launched.push({ sessionId: started.session.sessionId, cwd: started.start.input.cwd });
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  expect(stoppedRoots).toContain(stale.sessionRoot);
  expect(launched).toHaveLength(1);
  expect(launched[0]!.sessionId).not.toBe(stale.sessionId);
  expect(launched[0]!.cwd).toBe(config.start.input.cwd);
  expect(hosts.to(stale.sessionRoot)).toEqual([]);
  expect(published.at(-1)).toEqual({ [launched[0]!.sessionId]: 'room' });
});

it('hands its new session what the session it replaced was handed and never ran, ahead of the next message, once', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-moved-held-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const before = structuredClone(config);
  before.start.input.cwd = join(root, 'where-it-was');
  const stale = await existing(root, before);
  await assignTo(root, before, 1, 'room', stale.sessionId);
  // The kickoff reached the old session while it was starting, and never ran;
  // an earlier message it did take as a command, and stopped before acknowledging.
  const kickoff = addressed(3, 'room');
  const taken = addressed(4, 'room');
  const handoff = (event: AgentBridgeEvent) => ({
    type: 'handoff',
    sequence: event.sequence,
    roomId: 'room',
    messageId: (event.payload as { message_id: string }).message_id,
    event: { type: event.type, payload: event.payload, missed: null, room_context: null },
  });
  await writeFile(
    join(stale.sessionRoot, 'room-inbox.jsonl'),
    [handoff(taken), handoff(kickoff)].map((record) => JSON.stringify(record) + '\n').join('')
  );
  await writeFile(
    join(stale.sessionRoot, 'inbox.jsonl'),
    JSON.stringify({
      type: 'accepted',
      command: { commandId: 'taken', origin: { roomId: 'room', messageId: 'message-4' } },
    }) + '\n'
  );
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  hosts.supervision.stop = async () => {};
  const launched: string[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: started }) => {
      launched.push(started.session.sessionId);
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(5, 'room'));
    await eventually(() => settled(root));
    await eventually(
      () => launched.length === 1 && hosts.to(join(root, launched[0]!)).length === 2
    );
  } finally {
    abort.abort();
    await run;
  }
  expect(launched).toHaveLength(1);
  expect(
    hosts
      .to(join(root, launched[0]!))
      .map((request) => (request as { handoff?: { messageId: string } }).handoff?.messageId)
  ).toEqual(['message-3', 'message-5']);
  expect(hosts.to(stale.sessionRoot)).toEqual([]);
  // Given back by the old session, so it would not run it too if started again;
  // the one it had taken stays with it.
  expect(await roomInboxHolds(stale.sessionRoot, { roomId: 'room', messageId: 'message-3' })).toBe(
    false
  );
  expect(await roomInboxHolds(stale.sessionRoot, { roomId: 'room', messageId: 'message-4' })).toBe(
    true
  );
});

it('stops its live sessions once the agent’s directory moves, each once its turn has ended', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-live-moved-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const working = await existing(root, config);
  const idle = await existing(root, config);
  await assignTo(root, config, 1, 'room', working.sessionId);
  await assignTo(root, config, 2, 'elsewhere', idle.sessionId);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  await hosts.start(working.sessionRoot);
  await hosts.start(idle.sessionRoot);
  hosts.busy(working.sessionRoot, true);
  hosts.busy(idle.sessionRoot, false);
  const stoppedRoots: string[] = [];
  hosts.supervision.stop = async (sessionRoot) => {
    stoppedRoots.push(sessionRoot);
    hosts.exit(sessionRoot);
  };

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    const moved = structuredClone(config);
    moved.start.input.cwd = join(root, 'where-it-works-now');
    await writeFile(join(root, 'config.json.next'), JSON.stringify(moved));
    await rename(join(root, 'config.json.next'), join(root, 'config.json'));
    await eventually(() => stoppedRoots.length === 1);
    expect(stoppedRoots).toEqual([idle.sessionRoot]);
    await eventually(
      () => JSON.stringify(published.at(-1)) === JSON.stringify({ [working.sessionId]: 'room' })
    );
    hosts.busy(working.sessionRoot, false);
    await eventually(() => stoppedRoots.length === 2);
    expect(stoppedRoots[1]).toBe(working.sessionRoot);
    await eventually(() => JSON.stringify(published.at(-1)) === '{}');
  } finally {
    abort.abort();
    await run;
  }
  // Neither was restarted in the directory the agent left.
  expect(vi.mocked(ensureSharedProcess)).not.toHaveBeenCalled();
});

it('resets a room whose session works where its agent no longer does into a new session where it does', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-reset-moved-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const before = structuredClone(config);
  before.start.input.cwd = join(root, 'where-it-was');
  const stale = await existing(root, before);
  await assignTo(root, before, 1, 'room', stale.sessionId);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  const launched: { sessionId: string; cwd: string }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, config: started }) => {
      launched.push({ sessionId: started.session.sessionId, cwd: started.start.input.cwd });
      return hosts.start(sessionRoot);
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onSessionCommand!({
      sessionId: null,
      roomId: 'room',
      commandId: 'reset-room',
      body: { type: 'session.reset' },
    });
  } finally {
    abort.abort();
    await run;
  }
  expect(launched).toHaveLength(1);
  expect(launched[0]!.sessionId).not.toBe(stale.sessionId);
  expect(launched[0]!.cwd).toBe(config.start.input.cwd);
  expect(hosts.to(stale.sessionRoot)).toEqual([]);
  expect(published.at(-1)).toEqual({ [launched[0]!.sessionId]: 'room' });
});

it('reports which of its sessions are mid-turn, as their hosts start, go busy, go idle and exit', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-busy-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const first = await existing(root, config);
  const second = await existing(root, config);
  await assignTo(root, config, 1, 'room', first.sessionId);
  await assignTo(root, config, 2, 'elsewhere', second.sessionId);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  await hosts.start(first.sessionRoot);
  hosts.busy(first.sessionRoot, false);
  const control = new WatcherControl();
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    expect(control.health().busy).toEqual([]);
    hosts.busy(first.sessionRoot, true);
    expect(control.health().busy).toEqual([first.sessionId]);
    hosts.busy(first.sessionRoot, false);
    expect(control.health().busy).toEqual([]);
    // A host that has not said yet whether it is in a turn is not taken to be idle.
    await hosts.start(second.sessionRoot);
    expect(control.health().busy).toEqual([second.sessionId]);
    hosts.exit(second.sessionRoot);
    expect(control.health().busy).toEqual([]);
  } finally {
    abort.abort();
    await run;
  }
  expect(control.health().busy).toEqual([]);
});

/** Records, as a session's host does as it starts, the shape of the grants it started with. */
async function startedWith(sessionRoot: string, shape: string): Promise<void> {
  await writeFile(join(sessionRoot, 'services.json'), JSON.stringify({ shape }));
}

it('restarts live sessions once a service is granted to their agent, each once its turn has ended', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-regranted-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const working = await existing(root, config);
  const idle = await existing(root, config);
  const unrecorded = await existing(root, config);
  await assignTo(root, config, 1, 'room', working.sessionId);
  await assignTo(root, config, 2, 'elsewhere', idle.sessionId);
  await assignTo(root, config, 3, 'third', unrecorded.sessionId);
  await startedWith(working.sessionRoot, '[]');
  await startedWith(idle.sessionRoot, '[]');
  grantsNow.shape = '[]';
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  for (const session of [working, idle, unrecorded]) await hosts.start(session.sessionRoot);
  hosts.busy(working.sessionRoot, true);
  hosts.busy(idle.sessionRoot, false);
  hosts.busy(unrecorded.sessionRoot, false);
  const restarted: { root: string; resuming: boolean; restart: boolean }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(
    async ({ root: sessionRoot, resuming, restart }) => {
      restarted.push({ root: sessionRoot, resuming, restart });
      // The new host records the grants it started with, as `shared-daemon` does.
      await startedWith(sessionRoot, grantsNow.shape!);
      return { created: false };
    }
  );

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    // Nothing granted or taken away: every check leaves the sessions alone.
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(restarted).toEqual([]);
    grantsNow.shape = '[{"service":"google-workspace"}]';
    await eventually(() => restarted.length === 1);
    // The session in the middle of a turn is left to finish it, and one whose
    // host recorded nothing is not restarted on a guess.
    expect(restarted).toEqual([{ root: idle.sessionRoot, resuming: true, restart: true }]);
    hosts.busy(working.sessionRoot, false);
    await eventually(() => restarted.length === 2);
    expect(restarted[1]).toEqual({ root: working.sessionRoot, resuming: true, restart: true });
    await new Promise((resolve) => setTimeout(resolve, 100));
  } finally {
    abort.abort();
    await run;
    grantsNow.shape = null;
  }
  expect(restarted).toHaveLength(2);
});

it('checks granted services without reading the agent’s config.json again until it is replaced', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-grants-no-read-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const session = await existing(root, config);
  await assignTo(root, config, 1, 'room', session.sessionId);
  await startedWith(session.sessionRoot, '[]');
  grantsNow.shape = '[]';
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  await hosts.start(session.sessionRoot);
  hosts.busy(session.sessionRoot, false);

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  const ownConfig = join(root, 'config.json');
  try {
    await eventually(() => streams.length === 1);
    // Let the first pass, which does read it, settle.
    await new Promise((resolve) => setTimeout(resolve, 100));
    reads.length = 0;
    // Several grants checks (every 20 ms here) with nothing replaced.
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(reads.filter((path) => path === ownConfig)).toEqual([]);
  } finally {
    abort.abort();
    await run;
    grantsNow.shape = null;
  }
});

it.each([0, 1])(
  'stops a session holding a secret its owner revoked at the next grants check, saying why once, and removes its secret files, after %i failed stop(s)',
  async (failing) => {
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-secret-revoked-'));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    const session = await existing(root, config);
    await assignTo(root, config, 1, 'room', session.sessionId);
    const scope: SecretScope = {
      controllerId: 'controller-1',
      agentId: config.session.agentId,
      secretId: 'secret-1',
      name: 'EXAMPLE_API_KEY',
      expiresAt: null,
      delivery: 'env',
    };
    const granted = {
      grant_id: 'grant-1',
      revision: 1,
      scope,
      sealed: sealAgentSecret({
        publicKey: generateSealingKeyPair().publicKey,
        scope,
        value: 'example-secret-value',
      }),
    };
    const switchGrants = { now: [granted] as unknown[], reads: 0 };
    vi.stubGlobal(
      'fetch',
      vi.fn<typeof fetch>(async (url) => {
        if (!String(url).endsWith('/secret-grants')) return Response.json({ recorded: 1 });
        switchGrants.reads++;
        return Response.json({ grants: switchGrants.now });
      })
    );
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const hosts = sessionHosts();
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    let failures = failing;
    const stop = vi.fn(async (sessionRoot: string) => {
      if (failures-- > 0) throw new Error('the host would not stop');
      hosts.exit(sessionRoot);
    });
    hosts.supervision.stop = stop;
    await hosts.start(session.sessionRoot);
    hosts.busy(session.sessionRoot, false);
    const openStream: OpenAgentStream = Object.assign(
      (deps: AgentStreamDeps) => openSwitchStream(deps),
      {
        openSecret: Object.assign(async () => 'example-secret-value', {
          controllerId: 'controller-1',
        }),
      }
    );

    const abort = new AbortController();
    const run = runAgentHost(
      root,
      config,
      abort.signal,
      hosts.supervision,
      new WatcherControl(),
      openStream
    );
    try {
      await eventually(() => streams.length === 1);
      // Several checks (every 20 ms here) with no session holding a secret read none.
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(switchGrants.reads).toBe(0);
      const answer = await hosts.ask(
        session.sessionRoot,
        { agentId: config.session.agentId, sessionId: session.sessionId },
        { type: 'agent-secrets' }
      );
      expect(answer).toMatchObject({ ok: true, value: { secrets: [{ grantId: 'grant-1' }] } });
      await createSessionSecretsDir('controller-1', session.sessionId);
      switchGrants.now = [];
      await eventually(() => stop.mock.calls.length === failing + 1);
      expect(new Set(stop.mock.calls.map(([sessionRoot]) => sessionRoot))).toEqual(
        new Set([session.sessionRoot])
      );
      expect(hosts.to(session.sessionRoot).filter((request) => request?.type === 'notice')).toEqual(
        [
          {
            type: 'notice',
            message: expect.stringMatching(
              /holds the secret EXAMPLE_API_KEY and its owner revoked it/
            ),
          },
        ]
      );
      expect(error).toHaveBeenCalledTimes(failing);
      await eventually(async () => {
        try {
          await stat(sessionSecretsDir('controller-1', session.sessionId));
          return false;
        } catch {
          return true;
        }
      });
      // Its leases went with it: no more reads, and no second stop.
      const reads = switchGrants.reads;
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(switchGrants.reads).toBe(reads);
      expect(stop).toHaveBeenCalledTimes(failing + 1);
    } finally {
      abort.abort();
      await run;
    }
  }
);

it('hands a running session a secret given after it started, records it, and stops the session when it is revoked', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-secret-live-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const session = await existing(root, config);
  await assignTo(root, config, 1, 'room', session.sessionId);
  const scope: SecretScope = {
    controllerId: 'controller-1',
    agentId: config.session.agentId,
    secretId: 'secret-1',
    name: 'EXAMPLE_LIVE_KEY',
    expiresAt: null,
    delivery: 'env',
  };
  const granted = {
    grant_id: 'grant-1',
    revision: 1,
    scope,
    sealed: sealAgentSecret({
      publicKey: generateSealingKeyPair().publicKey,
      scope,
      value: 'example-live-value',
    }),
  };
  const switchGrants = { now: [] as unknown[] };
  const recorded: unknown[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn<typeof fetch>(async (url, init) => {
      if (String(url).endsWith('/secret-grants'))
        return Response.json({ grants: switchGrants.now });
      if (String(url).endsWith('/secret-deliveries')) recorded.push(JSON.parse(String(init?.body)));
      return Response.json({ recorded: 1 });
    })
  );
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  const stop = vi.fn(async (sessionRoot: string) => {
    hosts.exit(sessionRoot);
  });
  hosts.supervision.stop = stop;
  await hosts.start(session.sessionRoot);
  hosts.busy(session.sessionRoot, false);
  const openStream: OpenAgentStream = Object.assign(
    (deps: AgentStreamDeps) => openSwitchStream(deps),
    {
      openSecret: Object.assign(async () => 'example-live-value', { controllerId: 'controller-1' }),
    }
  );
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openStream
  );
  try {
    await eventually(() => streams.length === 1);
    const answer = await hosts.ask(
      session.sessionRoot,
      { agentId: config.session.agentId, sessionId: session.sessionId },
      { type: 'agent-secrets' }
    );
    expect(answer).toMatchObject({
      ok: true,
      value: { controllerId: 'controller-1', secrets: [] },
    });
    switchGrants.now = [granted];
    const handed = () =>
      hosts.to(session.sessionRoot).filter((request) => request?.type === 'agent-secret');
    await eventually(() => handed().length === 1);
    expect(handed()[0]).toEqual({
      type: 'agent-secret',
      secret: { grantId: 'grant-1', scope, value: 'example-live-value' },
    });
    expect(recorded).toEqual([
      { session_id: session.sessionId, deliveries: [{ grant_id: 'grant-1', revision: 1 }] },
    ]);
    expect(hosts.links.redactions.text('example-live-value')).toBe('[REDACTED]');
    // Offered once: later checks hand it nothing more.
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(handed()).toHaveLength(1);
    await createSessionSecretsDir('controller-1', session.sessionId);
    switchGrants.now = [];
    await eventually(() => stop.mock.calls.length === 1);
    expect(hosts.to(session.sessionRoot).filter((request) => request?.type === 'notice')).toEqual([
      {
        type: 'notice',
        message: expect.stringMatching(
          /holds the secret EXAMPLE_LIVE_KEY and its owner revoked it/
        ),
      },
    ]);
    await eventually(async () => {
      try {
        await stat(sessionSecretsDir('controller-1', session.sessionId));
        return false;
      } catch {
        return true;
      }
    });
  } finally {
    abort.abort();
    await run;
  }
});

it('restarts a session for its agent’s granted services once, even if it comes back without them', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-regranted-once-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const session = await existing(root, config);
  await assignTo(root, config, 1, 'room', session.sessionId);
  await startedWith(session.sessionRoot, '[]');
  grantsNow.shape = '[{"service":"google-workspace"}]';
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  await hosts.start(session.sessionRoot);
  hosts.busy(session.sessionRoot, false);
  // The new host fails to read the grants itself, so it records the old ones.
  vi.mocked(ensureSharedProcess).mockImplementation(async () => ({ created: false }));

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => vi.mocked(ensureSharedProcess).mock.calls.length === 1);
    await new Promise((resolve) => setTimeout(resolve, 150));
  } finally {
    abort.abort();
    await run;
    grantsNow.shape = null;
  }
  expect(ensureSharedProcess).toHaveBeenCalledTimes(1);
});

it('restarts a session’s host before handing it a reset, when its agent’s services changed', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-reset-regranted-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const granted = await existing(root, config);
  const unchanged = await existing(root, config);
  await startedWith(granted.sessionRoot, '[]');
  await startedWith(unchanged.sessionRoot, '[{"service":"google-workspace"}]');
  grantsNow.shape = '[{"service":"google-workspace"}]';
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const hosts = sessionHosts();
  await hosts.start(granted.sessionRoot);
  await hosts.start(unchanged.sessionRoot);
  const order: string[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(async ({ root: sessionRoot, restart }) => {
    order.push(`restart ${sessionRoot} ${restart}`);
    await startedWith(sessionRoot, grantsNow.shape!);
    return { created: false };
  });
  const reset = (sessionId: string) => ({
    sessionId,
    commandId: `reset-${sessionId}`,
    body: { type: 'session.reset' },
  });

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onSessionCommand!(reset(granted.sessionId));
    order.push(...hosts.to(granted.sessionRoot).map((request) => request.type));
    await streams[0]!.onSessionCommand!(reset(unchanged.sessionId));
  } finally {
    abort.abort();
    await run;
    grantsNow.shape = null;
  }
  expect(order.slice(0, 2)).toEqual([`restart ${granted.sessionRoot} true`, 'command']);
  expect(hosts.to(unchanged.sessionRoot)).toEqual([
    { type: 'command', command: reset(unchanged.sessionId), requesterName: null, direct: false },
  ]);
  expect(vi.mocked(ensureSharedProcess).mock.calls.map(([input]) => input.root)).toEqual([
    granted.sessionRoot,
  ]);
});

it('gives a room a new session once the one serving it has been stopped', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-stopped-owner-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const owner = await existing(root, config);
  await assignTo(root, config, 1, 'room', owner.sessionId);
  await writeFile(
    join(owner.sessionRoot, 'inbox.jsonl'),
    JSON.stringify({ type: 'stopped' }) + '\n'
  );
  const hosts = sessionHosts();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  const sessions = (await AgentHostAssignments.open(root)).sessions();
  expect(sessions).toHaveLength(2);
  expect(sessions.at(-1)!.session.sessionId).not.toBe(owner.sessionId);
  expect(hosts.to(owner.sessionRoot)).toEqual([]);
  // The room is the new session's now, and Switch was told.
  expect(published.at(-1)).toEqual({ [sessions.at(-1)!.session.sessionId]: 'room' });
  expect(hosts.to(join(root, sessions.at(-1)!.session.sessionId))).toMatchObject([
    { type: 'room', handoff: { messageId: 'message-2' } },
  ]);
});

it('forgets a session Console deleted, so its room starts a new one', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-deleted-owner-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const owner = await existing(root, config);
  await assignTo(root, config, 1, 'room', owner.sessionId);
  const hosts = sessionHosts();
  const control = new WatcherControl();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await control.forget(owner.sessionId);
    await expect(stat(owner.sessionRoot)).rejects.toMatchObject({ code: 'ENOENT' });
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => settled(root));
  } finally {
    abort.abort();
    await run;
  }
  const sessions = (await AgentHostAssignments.open(root)).sessions();
  const fresh = sessions.at(-1)!.session.sessionId;
  expect(fresh).not.toBe(owner.sessionId);
  expect(hosts.to(owner.sessionRoot)).toEqual([]);
  expect(published.at(-1)).toEqual({ [fresh]: 'room' });
  expect(hosts.to(join(root, fresh))).toMatchObject([
    { type: 'room', handoff: { messageId: 'message-2' } },
  ]);
});

it('passes an approval answer to the session it is for, and only that one', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-approvals-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const own = await existing(root, config);
  const otherConfig = structuredClone(config);
  otherConfig.session.agentId = randomUUID();
  const other = await existing(root, otherConfig);
  const hosts = sessionHosts();
  // Both running, so what keeps the other agent's session out is whose it is.
  await hosts.start(own.sessionRoot);
  await hosts.start(other.sessionRoot);
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  const outcome = (sessionId: string) => ({
    session_id: sessionId,
    request_id: 'permission',
    state: 'answered' as const,
    answer: '0',
    answered_by: '@person:test',
    answered_at: null,
  });
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onApprovalOutcome!(outcome(own.sessionId));
    await streams[0]!.onApprovalOutcome!(outcome(other.sessionId));
    await streams[0]!.onApprovalOutcome!(outcome(randomUUID()));
    expect(hosts.to(own.sessionRoot)).toEqual([{ type: 'approvals' }]);
    expect(hosts.to(other.sessionRoot)).toEqual([]);
    expect(ensureSharedProcess).not.toHaveBeenCalled();
  } finally {
    abort.abort();
    await run;
  }
});

it('hands a relayed command to the session it names, and only if it runs here', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-relay-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const own = await existing(root, config);
  const idle = await existing(root, config);
  const otherConfig = structuredClone(config);
  otherConfig.session.agentId = randomUUID();
  const other = await existing(root, otherConfig);
  const hosts = sessionHosts();
  await hosts.start(own.sessionRoot);
  await hosts.start(other.sessionRoot);
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  const command = (sessionId: string) => ({ sessionId, commandId: `command-${sessionId}` });
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onSessionCommand!(command(own.sessionId));
    await streams[0]!.onSessionCommand!(command(other.sessionId));
    // This agent's, but with nothing running it: dropped and said, not started.
    await streams[0]!.onSessionCommand!(command(idle.sessionId));
    expect(hosts.to(own.sessionRoot)).toEqual([
      { type: 'command', command: command(own.sessionId), requesterName: null, direct: false },
    ]);
    expect(hosts.to(other.sessionRoot)).toEqual([]);
    expect(hosts.to(idle.sessionRoot)).toEqual([]);
    expect(ensureSharedProcess).not.toHaveBeenCalled();
    const dropped = warn.mock.calls.map((call) => String(call[0]));
    expect(
      dropped.some((line) => line.includes(`Dropped command command-${other.sessionId}`))
    ).toBe(true);
    expect(dropped.some((line) => line.includes(`Dropped command command-${idle.sessionId}`))).toBe(
      true
    );
  } finally {
    abort.abort();
    await run;
  }
});

it('starts the host of a session a failure took down, to hand it a retry', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-retry-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const faulted = await existing(root, config);
  const hosts = sessionHosts();
  vi.mocked(ensureSharedProcess).mockImplementation(async ({ root: sessionRoot }) => {
    await hosts.start(sessionRoot);
    return { created: false };
  });
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  const retry = {
    sessionId: faulted.sessionId,
    commandId: 'retry-1',
    body: { type: 'message.retry', messageId: 'm1' },
  };
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onSessionCommand!(retry);
    expect(vi.mocked(ensureSharedProcess).mock.calls.map(([input]) => input.root)).toEqual([
      faulted.sessionRoot,
    ]);
    expect(hosts.to(faulted.sessionRoot)).toEqual([
      { type: 'command', command: retry, requesterName: null, direct: false },
    ]);
  } finally {
    abort.abort();
    await run;
  }
});

it('stops stating a session placed in a room Switch says the agent is not in, and keeps the rest', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-gone-room-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const stale = await existing(root, config);
  const live = await existing(root, config);
  await writeFile(
    join(root, 'placements.json'),
    JSON.stringify({ placements: { [stale.sessionId]: 'room-deleted', [live.sessionId]: 'room' } })
  );
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  placementsRefusal.refusedRooms = ['room-deleted'];
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    sessionHosts().supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    streams[0]!.onConnected!();
    await eventually(() => published.length >= 1);
    placementsRefusal.refusedRooms = [];
    await eventually(
      async () =>
        JSON.parse(await readFile(join(root, 'placements.json'), 'utf8')).placements[
          stale.sessionId
        ] === undefined
    );
    const before = published.length;
    streams[0]!.onConnected!();
    await eventually(() => published.length === before + 1);
    expect(published.at(-1)).toEqual({ [live.sessionId]: 'room' });
  } finally {
    abort.abort();
    await run;
  }
});

it('drops a session’s placement once its room is deleted, and the live session keeps its room', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-room-deleted-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const deleted = await existing(root, config);
  const live = await existing(root, config);
  await writeFile(
    join(root, 'placements.json'),
    JSON.stringify({
      placements: { [deleted.sessionId]: 'room-deleted', [live.sessionId]: 'room' },
    })
  );
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    sessionHosts().supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    // The controller's hub says the chat is gone, as Switch told it.
    await streams[0]!.onRoomGone!({ roomId: 'room-deleted', sessionId: deleted.sessionId });
    expect(JSON.parse(await readFile(join(root, 'placements.json'), 'utf8')).placements).toEqual({
      [live.sessionId]: 'room',
    });
    await eventually(() => published.length >= 1);
    expect(published.at(-1)).toEqual({ [live.sessionId]: 'room' });
  } finally {
    abort.abort();
    await run;
  }
});

it('keeps a placement when Switch could not be asked, rather than taking it for gone', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-unanswered-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const placed = await existing(root, config);
  await writeFile(
    join(root, 'placements.json'),
    JSON.stringify({ placements: { [placed.sessionId]: 'room' } })
  );
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  placementsRefusal.error = new Error('HTTP 503');
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    sessionHosts().supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    streams[0]!.onConnected!();
    await eventually(() => published.length >= 1);
    expect(
      JSON.parse(await readFile(join(root, 'placements.json'), 'utf8')).placements[placed.sessionId]
    ).toBe('room');
  } finally {
    abort.abort();
    await run;
  }
});

it('hands a room control to the session working in its room, when Switch names only the room', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-room-control-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const placed = await existing(root, config);
  await writeFile(
    join(root, 'placements.json'),
    JSON.stringify({ placements: { [placed.sessionId]: 'room-a' } })
  );
  const hosts = sessionHosts();
  await hosts.start(placed.sessionRoot);
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onSessionCommand!({
      sessionId: null,
      roomId: 'room-a',
      commandId: 'c1',
      direct: true,
    });
    await streams[0]!.onSessionCommand!({ sessionId: null, roomId: 'room-z', commandId: 'c2' });
    expect(hosts.to(placed.sessionRoot)).toEqual([
      {
        type: 'command',
        command: { sessionId: placed.sessionId, commandId: 'c1' },
        requesterName: null,
        direct: true,
      },
    ]);
    expect(
      warn.mock.calls.some((call) =>
        String(call[0]).includes(
          'Dropped command c2: no session of this agent works in room room-z'
        )
      )
    ).toBe(true);
  } finally {
    abort.abort();
    await run;
  }
});

it('refuses to run without being the parent of its sessions', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-detached-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const detached: Supervision = {
    build: 'build',
    start: async () => {},
    stop: async () => {},
    links: null,
  };
  await expect(
    runAgentHost(
      root,
      config,
      new AbortController().signal,
      detached,
      new WatcherControl(),
      openSwitchStream
    )
  ).rejects.toThrow('parent of its sessions');
});

it('hands a message to its session over the IPC pipe and releases it once taken', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-ipc-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => hosts.requests.length === 1);
    await eventually(async () =>
      (await readFile(join(root, 'assignments.jsonl'), 'utf8')).includes('released')
    );
  } finally {
    abort.abort();
    await run;
  }

  expect(hosts.requests.map((entry) => entry.request)).toMatchObject([
    {
      type: 'room',
      handoff: {
        sequence: 1,
        roomId: 'room',
        messageId: 'message-1',
        event: { type: 'message', payload: { body: 'Run the check' } },
      },
    },
  ]);
  const journal = await AgentHostAssignments.open(root);
  // Released on the host's acknowledgement, so nothing is left to route again.
  expect(journal.pending()).toEqual([]);
  expect(journal.cursor).toBe(1);
});

it('reports its connection and placements as they change, and why it stopped', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-health-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const placed = await existing(root, config);
  const hosts = sessionHosts();
  const control = new WatcherControl();
  const heard: { state: string; detail: string | null; placements: Record<string, string> }[] = [];
  control.onHealth(({ state, detail, placements }) => heard.push({ state, detail, placements }));
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const run = runAgentHost(
    root,
    config,
    new AbortController().signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  await eventually(() => streams.length === 1);
  expect(control.health()).toMatchObject({ state: 'connecting', placements: {} });
  streams[0]!.onConnected!();
  await control.place(placed.sessionId, 'room');
  streams[0]!.onDisconnected!({ error: 'HTTP 502: bad gateway' });
  streams[0]!.onConnected!();
  streams[0]!.onEvicted({ code: 'taken_over', reason: 'another client attached', roomId: null });
  await run;

  expect(heard).toEqual([
    { state: 'connecting', detail: null, placements: {} },
    { state: 'connected', detail: null, placements: {} },
    { state: 'connected', detail: null, placements: { [placed.sessionId]: 'room' } },
    {
      state: 'disconnected',
      detail: 'HTTP 502: bad gateway',
      placements: { [placed.sessionId]: 'room' },
    },
    { state: 'connected', detail: null, placements: { [placed.sessionId]: 'room' } },
    { state: 'taken-over', detail: 'another client attached', placements: {} },
  ]);
});

it('reports a room connection that is turned off, and a watcher that failed', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-health-off-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  const control = new WatcherControl();

  const run = runAgentHost(
    root,
    config,
    new AbortController().signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  await eventually(() => streams.length === 1);
  await writeFlags(root, { enabled: false, spawn: false });
  await run;
  expect(control.health()).toMatchObject({ state: 'disabled', detail: null, placements: {} });

  await writeFlags(root, { enabled: true, spawn: true });
  await rm(join(root, 'credentials.json'));
  await expect(
    runAgentHost(
      root,
      config,
      new AbortController().signal,
      hosts.supervision,
      control,
      openSwitchStream
    )
  ).rejects.toThrow('credentials.json');
  expect(control.health().state).toBe('not-running');
  expect(control.health().detail).toContain('credentials.json');
});

/** Answers the Switch operations the watcher calls as a session, recording each. */
function switchOperations(answers: { owner: string | null; refuseTargeted?: boolean }) {
  const calls: { name: string; body: Record<string, unknown>; session: string | null }[] = [];
  vi.stubGlobal('fetch', async (url: string, init: RequestInit = {}) => {
    const name = String(url).split('/ops/')[1] ?? '';
    const headers = init.headers as Record<string, string>;
    calls.push({
      name,
      body: JSON.parse(String(init.body ?? '{}')),
      session: headers['X-Switch-Session-Id'] ?? null,
    });
    if (name === 'get_agent_detail')
      return new Response(JSON.stringify({ result: { owner_name: answers.owner } }));
    if (name === 'send_targeted_message' && answers.refuseTargeted)
      return new Response('Targets not in room: ada', { status: 400 });
    return new Response(JSON.stringify({ result: { event_id: 'posted' } }));
  });
  return calls;
}

const SIGN_IN = 'Run claude auth login on this device to sign in.';

it('stops starting a session whose host failed, keeps its message, and tells its owner once', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-failed-start-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  hosts.fail = SIGN_IN;
  const calls = switchOperations({ owner: 'ada' });
  const error = vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    const first = addressed(1, 'room');
    (first.payload as { thread_id?: string }).thread_id = 'thread-root';
    const started = Date.now();
    await streams[0]!.onEvent!(first);
    await eventually(() => calls.some((call) => call.name === 'send_targeted_message'));
    // Told at once rather than after the wait for a host to come up.
    expect(Date.now() - started).toBeLessThan(5000);
    const sessionId = placementsOf(published).room!;
    expect(calls.map((call) => call.name)).toEqual(['get_agent_detail', 'send_targeted_message']);
    expect(calls[1]).toEqual({
      name: 'send_targeted_message',
      session: sessionId,
      body: {
        body: `I couldn't start a session, and it needs you to fix it: ${SIGN_IN} Then address me again.`,
        target_names: ['ada'],
        thread_id: 'thread-root',
      },
    });
    // No retry loop: nothing starts the host again on its own.
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(vi.mocked(ensureSharedProcess)).toHaveBeenCalledTimes(1);
    expect(error.mock.calls.some((call) => String(call[0]).includes(SIGN_IN))).toBe(true);

    // A later message tries once more, and that message is answered too.
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() => vi.mocked(ensureSharedProcess).mock.calls.length === 2);
    await eventually(
      () => calls.filter((call) => call.name === 'send_targeted_message').length === 2
    );
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(vi.mocked(ensureSharedProcess)).toHaveBeenCalledTimes(2);
    expect(calls.filter((call) => call.name === 'send_targeted_message')).toHaveLength(2);

    // Both messages are still owed.
    expect((await AgentHostAssignments.open(root)).pending().map((e) => e.messageId)).toEqual([
      'message-1',
      'message-2',
    ]);

    // Started from Console once it is fixed: the waiting messages go to it.
    hosts.fail = null;
    await hosts.start(join(root, sessionId));
    await eventually(() => settled(root));
    expect(
      hosts.to(join(root, sessionId)).map((request) => (request as { handoff: Handoff }).handoff)
    ).toMatchObject([{ messageId: 'message-1' }, { messageId: 'message-2' }]);
  } finally {
    abort.abort();
    await run;
  }
});

it('still tells the owner a session could not start when its placements are not taken', async () => {
  // A statement that is refused (the controller hub reconnecting, say) used
  // to skip the notice after it, and the notice is sent once per message, so
  // the room heard nothing.
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-failed-start-unplaced-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  hosts.fail = SIGN_IN;
  const calls = switchOperations({ owner: 'ada' });
  placementsRefusal.error = new Error('the agent controller hub is not connected');
  vi.spyOn(console, 'error').mockImplementation(() => {});
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => calls.some((call) => call.name === 'send_targeted_message'));
    expect(calls.find((call) => call.name === 'send_targeted_message')?.body).toMatchObject({
      body: `I couldn't start a session, and it needs you to fix it: ${SIGN_IN} Then address me again.`,
      target_names: ['ada'],
    });
    expect(
      warn.mock.calls.some(([line]) =>
        String(line).startsWith('Could not state the session placements before telling room room')
      )
    ).toBe(true);
  } finally {
    abort.abort();
    await run;
  }
});

it('tells the room without addressing anyone when the owner cannot be addressed, and survives a refused post', async () => {
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-failed-owner-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  hosts.fail = SIGN_IN;
  const calls = switchOperations({ owner: 'ada', refuseTargeted: true });
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const error = vi.spyOn(console, 'error').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    await eventually(() => calls.some((call) => call.name === 'post_message'));
    expect(calls.find((call) => call.name === 'post_message')!.body).toEqual({
      body: `I couldn't start a session, and my owner (ada) needs to fix it: ${SIGN_IN} Then address me again.`,
    });
    expect(warn.mock.calls.some((call) => String(call[0]).includes('Targets not in room'))).toBe(
      true
    );

    // A different failure is news, and a post Switch refuses is logged, not fatal.
    hosts.fail = 'The provider executable is missing.';
    vi.stubGlobal('fetch', async () => new Response('down', { status: 503 }));
    await streams[0]!.onEvent!(addressed(2, 'room'));
    await eventually(() =>
      error.mock.calls.some((call) =>
        String(call[0]).includes('Could not tell room room that session')
      )
    );
    expect(streams).toHaveLength(1);
  } finally {
    abort.abort();
    await run;
  }
});

/** The last placements map the watcher stated to Switch, room → session. */
function placementsOf(maps: Record<string, string>[]): Record<string, string> {
  return Object.fromEntries(
    Object.entries(maps.at(-1) ?? {}).map(([session, room]) => [room, session])
  );
}

it('tells the room once a session keeps not taking a message, instead of starting it forever', async () => {
  // A host that is up but never takes the message — it hung up its pipe and
  // stayed alive — used to be started again every few seconds, for ever,
  // with nobody told.
  vi.useFakeTimers({ shouldAdvanceTime: true, toFake: ['setTimeout', 'clearTimeout'] });
  const root = await mkdtemp(join(tmpdir(), 'shared-watch-restart-cap-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  hosts.drop = true;
  const calls = switchOperations({ owner: 'ada' });
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  const error = vi.spyOn(console, 'error').mockImplementation(() => {});

  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await streams[0]!.onEvent!(addressed(1, 'room'));
    // Bounded by real time, not by a count of fake seconds: each restart reads
    // the agent's template from disk, which advancing fake time does not wait for.
    const deadline = performance.now() + 20_000;
    while (
      !calls.some((call) => call.name === 'send_targeted_message') &&
      performance.now() < deadline
    ) {
      await vi.advanceTimersByTimeAsync(1000);
      await new Promise((resolve) => setImmediate(resolve));
    }
    const told = calls.filter((call) => call.name === 'send_targeted_message');
    expect(told).toHaveLength(1);
    expect(String((told[0]!.body as { body: string }).body)).toContain(
      `after being started ${MAX_HOST_RESTARTS} times`
    );
    expect(error.mock.calls.some((call) => String(call[0]).includes('stay queued'))).toBe(true);

    // And it stops: nothing starts the host again on its own.
    const starts = vi.mocked(ensureSharedProcess).mock.calls.length;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(vi.mocked(ensureSharedProcess).mock.calls.length).toBe(starts);
    // The message is still owed, for when the session can take it.
    expect((await AgentHostAssignments.open(root)).pending().map((e) => e.messageId)).toEqual([
      'message-1',
    ]);
  } finally {
    abort.abort();
    await run;
    vi.useRealTimers();
  }
});

/** The host is given a retry interval of an hour, so only what it does at once is seen. */
const NO_RETRY_MS = 60 * 60 * 1000;
const HELD_ANSWER_MS = 5000;
const PROPERTY_RUNS = Number(process.env.PROPERTY_RUNS ?? 15);

type Step = { kind: 'address'; room: string } | { kind: 'toggle' };

const steps = fc.array(
  fc.oneof(
    fc.record({ kind: fc.constant('address' as const), room: fc.constantFrom('r0', 'r1', 'r2') }),
    fc.record({ kind: fc.constant('toggle' as const) })
  ),
  { maxLength: 12 }
);

/**
 * `session.controller-starts-on-addressed`: a controller starts a session for
 * a room that has none exactly when it may, holds the room's events when it
 * may not and starts the session once it may, and never has two for one room.
 * The model is a set of rooms with a session and a set with events held; every
 * step moves it the way the controller is meant to, and the journal, the
 * sessions launched and the placements stated to Switch must agree with it.
 *
 * @property session.controller-starts-on-addressed
 */
it.each([{ startsOn: true }, { startsOn: false }])(
  'starts a session for an addressed room exactly when it may (starting with spawning $startsOn)',
  async ({ startsOn }) => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    await fc.assert(
      fc.asyncProperty(steps, async (run: Step[]) => {
        streams.length = 0;
        declarations.length = 0;
        published.length = 0;
        vi.mocked(ensureSharedProcess).mockReset();
        const root = await mkdtemp(join(tmpdir(), 'shared-watch-property-'));
        roots.push(root);
        paths.root = root;
        const config = await spawning(root);
        if (!startsOn) await stopSpawning(root);
        const { supervision } = sessionHosts();
        const abort = new AbortController();
        const running = runAgentHost(
          root,
          config,
          abort.signal,
          supervision,
          new WatcherControl(),
          openSwitchStream,
          { box: false, retryMs: NO_RETRY_MS }
        );
        try {
          await eventually(() => streams.length === 1);
          let on = startsOn;
          const placed = new Set<string>();
          const held = new Set<string>();
          let sequence = 0;
          const disagreement = async (): Promise<string | null> => {
            const journal = await AgentHostAssignments.open(root);
            const rooms = [...new Set(journal.pending().map((entry) => entry.roomId))].sort();
            if (rooms.join() !== [...held].sort().join())
              return `rooms with events held are ${rooms}, not ${[...held]}`;
            if (journal.sessions().length !== placed.size)
              return `${journal.sessions().length} sessions, not ${placed.size}`;
            const launches = vi.mocked(ensureSharedProcess).mock.calls.length;
            if (launches !== placed.size) return `${launches} launches, not ${placed.size}`;
            const stated = Object.values(published.at(-1) ?? {});
            if (stated.length !== new Set(stated).size)
              return `a room has two sessions in the placements ${stated}`;
            if ([...new Set(stated)].sort().join() !== [...placed].sort().join())
              return `the placements are ${stated}, not ${[...placed]}`;
            return null;
          };
          // The host publishes placements and launches sessions after the
          // event is handed over, so what it says is read until it agrees.
          const agrees = async (when: string) => {
            let found = await disagreement();
            for (let attempt = 0; found !== null && attempt < 600; attempt++) {
              await new Promise((resolve) => setTimeout(resolve, 5));
              found = await disagreement();
            }
            expect(found, when).toBeNull();
          };
          for (const step of run) {
            if (step.kind === 'address') {
              await streams[0]!.onEvent!(addressed(++sequence, step.room));
              if (!placed.has(step.room)) {
                if (on && !held.has(step.room)) placed.add(step.room);
                else held.add(step.room);
              }
              await agrees(`after ${step.room} was addressed`);
            } else {
              const before = declarations.length;
              on = !on;
              await writeFlags(root, { enabled: true, spawn: on });
              await eventually(() => declarations.length > before);
              if (on) {
                // The host has no retry within the hour, so a host that waited
                // for one to answer what was held fails here.
                const until = Date.now() + HELD_ANSWER_MS;
                while (!(await settled(root)) && Date.now() < until)
                  await new Promise((resolve) => setTimeout(resolve, 5));
                expect(
                  await settled(root),
                  'held events answered when spawning was turned on'
                ).toBe(true);
                for (const room of held) placed.add(room);
                held.clear();
              }
              await agrees(`after spawning was turned ${on ? 'on' : 'off'}`);
            }
          }
        } finally {
          abort.abort();
          await running;
        }
      }),
      { numRuns: PROPERTY_RUNS }
    );
  },
  PROPERTY_RUNS * 20_000
);
describe('room for sessions on this machine', () => {
  const quietList = { info: () => {}, warn: () => {} };
  const posts = (calls: ReturnType<typeof switchOperations>) =>
    calls.filter((call) => call.name === 'post_message').map((call) => call.body.body);

  async function machineHost(name: string, room: SessionRoom, waits: RoomWaitList) {
    const root = await mkdtemp(join(tmpdir(), name));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    const hosts = sessionHosts();
    const calls = switchOperations({ owner: 'ada' });
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'info').mockImplementation(() => {});
    const control = new WatcherControl();
    const reports = vi.spyOn(control, 'report');
    const abort = new AbortController();
    const run = runAgentHost(
      root,
      config,
      abort.signal,
      hosts.supervision,
      control,
      openSwitchStream,
      { box: false, waits, room }
    );
    await eventually(() => streams.length === 1);
    return {
      root,
      config,
      hosts,
      calls,
      reports,
      send: (sequence: number, roomId: string) => streams[0]!.onEvent!(addressed(sequence, roomId)),
      stop: async () => {
        abort.abort();
        await run;
      },
    };
  }

  it('starts every session under the cap as before, telling no room anything', async () => {
    const waits = new RoomWaitList({ retryMs: 20, log: quietList });
    const host = await machineHost('shared-watch-room-under-', new SessionRoom(3), waits);
    try {
      await host.send(1, 'one');
      await host.send(2, 'two');
      await host.send(3, 'three');
      await eventually(() => host.hosts.requests.length === 3);
    } finally {
      await host.stop();
    }
    expect(vi.mocked(ensureSharedProcess)).toHaveBeenCalledTimes(3);
    expect(posts(host.calls)).toEqual([]);
    expect(waits.size).toBe(0);
  });

  it('starts no session past the cap: the room waits, is told so once, and starts when one ends', async () => {
    const waits = new RoomWaitList({ retryMs: 20, log: quietList });
    const host = await machineHost('shared-watch-room-full-', new SessionRoom(1), waits);
    try {
      await host.send(1, 'first');
      await eventually(() => host.hosts.requests.length === 1);
      await host.send(2, 'second');
      await eventually(() => posts(host.calls).length === 1);
      expect(posts(host.calls)).toEqual([WAITING_FOR_A_SESSION_MESSAGE]);
      expect(vi.mocked(ensureSharedProcess)).toHaveBeenCalledTimes(1);
      expect(waits.count(host.config.session.agentId).count).toBe(1);
      // What Console's "Waiting for room" card and the controller's report read.
      expect(host.reports.mock.calls.some(([change]) => change.waitingForRoom?.count === 1)).toBe(
        true
      );
      expect(await readFile(join(host.root, 'assignments.jsonl'), 'utf8')).toContain('"waiting"');

      // The first room's session ends: the second's starts and takes its message.
      host.hosts.exit(host.hosts.requests[0]!.root);
      await eventually(() => host.hosts.requests.length === 2);
      await eventually(() => settled(host.root));
    } finally {
      await host.stop();
    }
    expect(vi.mocked(ensureSharedProcess)).toHaveBeenCalledTimes(2);
    expect(host.hosts.requests[1]!.request).toMatchObject({
      type: 'room',
      handoff: { roomId: 'second', messageId: 'message-2' },
    });
    expect(posts(host.calls)).toEqual([WAITING_FOR_A_SESSION_MESSAGE]);
    expect(waits.size).toBe(0);
  });

  it('lets a message go with the stopped line, never silently, once the wait line is full', async () => {
    const waits = new RoomWaitList({ max: 1, retryMs: 60_000, log: quietList });
    const host = await machineHost('shared-watch-room-line-', new SessionRoom(1), waits);
    try {
      await host.send(1, 'first');
      await eventually(() => host.hosts.requests.length === 1);
      await host.send(2, 'second');
      await host.send(3, 'third');
      await eventually(() => posts(host.calls).length === 2);
      expect(await readFile(join(host.root, 'assignments.jsonl'), 'utf8')).toContain(
        'no room in time (list full)'
      );
    } finally {
      await host.stop();
    }
    expect(posts(host.calls)).toHaveLength(2);
    expect(new Set(posts(host.calls))).toEqual(
      new Set([WAITING_FOR_A_SESSION_MESSAGE, STOPPED_WAITING_FOR_A_SESSION_MESSAGE])
    );
    expect(vi.mocked(ensureSharedProcess)).toHaveBeenCalledTimes(1);
  });
});

it('restarts idle sessions written by the real launch only when their skills really change', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-sync-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const digest = (n: number) => String(n).repeat(64);
  const index = (d: number) => ({
    skills: [
      { name: 'runbook', digest: digest(d) },
      { name: 'room-only', digest: digest(7) },
    ],
    own: [0],
    rooms: { room: [1] },
  });
  await writeSkillIndexFile(root, { index: index(1) });
  const template = await withSkillIndexFile(root, config);
  const actual = await vi.importActual<typeof import('./launch')>('./launch');
  const hosts = sessionHosts();
  hosts.supervision.stop = async () => {};
  const a = await existing(root, config);
  const b = await existing(root, config);
  // Each session as the real launch writes it under the template: its skills beside its config.
  for (const [s, room] of [
    [a, 'room'],
    [b, null],
  ] as const) {
    const saved = sharedConfigSchema.parse(
      JSON.parse(await readFile(join(s.sessionRoot, 'config.json'), 'utf8'))
    );
    await rm(join(s.sessionRoot, 'config.json'));
    await actual.ensureSharedProcess({
      root: s.sessionRoot,
      config: withDefinitionOf(saved, template, room),
      resuming: false,
      watcher: false,
      restart: false,
      supervision: hosts.supervision,
      startSource: null,
    });
    await startedWith(s.sessionRoot, '[]');
  }
  await assignTo(root, config, 1, 'room', a.sessionId);
  await assignTo(root, config, 2, 'elsewhere', b.sessionId);
  grantsNow.shape = '[]';
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  await hosts.start(a.sessionRoot);
  await hosts.start(b.sessionRoot);
  hosts.busy(a.sessionRoot, false);
  hosts.busy(b.sessionRoot, false);
  const restarted: string[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(async (input) => {
    restarted.push(input.root);
    return actual.ensureSharedProcess(input);
  });
  const settle = () => new Promise((resolve) => setTimeout(resolve, 600));
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    template,
    abort.signal,
    hosts.supervision,
    new WatcherControl(),
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    // About 30 definition checks with nothing changed: nothing restarts.
    await settle();
    expect(restarted).toEqual([]);
    // A skill edited: each session is redone once, then left alone.
    await writeSkillIndexFile(root, { index: index(2) });
    await writeFile(join(root, 'config.json.next'), JSON.stringify(config));
    await replaceFile(join(root, 'config.json.next'), join(root, 'config.json'));
    await settle();
    const once = restarted.length;
    expect(new Set(restarted)).toEqual(new Set([a.sessionRoot, b.sessionRoot]));
    await settle();
    expect(restarted).toHaveLength(once);
    // Something at a session's index path that can't be written: no temp files pile up.
    await rm(join(a.sessionRoot, SKILL_INDEX_FILE));
    await mkdir(join(a.sessionRoot, SKILL_INDEX_FILE));
    await settle();
    const leftovers = (await readdir(a.sessionRoot)).filter((name) =>
      name.startsWith(`${SKILL_INDEX_FILE}.`)
    );
    expect(leftovers).toEqual([]);
  } finally {
    abort.abort();
    await run;
    grantsNow.shape = null;
  }
});

it('restarts a session moved to another room with that room’s skills, once idle', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-moved-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const digest = (n: number) => String(n).repeat(64);
  await writeSkillIndexFile(root, {
    index: {
      skills: [
        { name: 'deploy', digest: digest(1) },
        { name: 'deploy', digest: digest(2) },
      ],
      own: [],
      rooms: { room: [0], elsewhere: [1] },
    },
  });
  const template = await withSkillIndexFile(root, config);
  const actual = await vi.importActual<typeof import('./launch')>('./launch');
  const hosts = sessionHosts();
  hosts.supervision.stop = async () => {};
  const a = await existing(root, config);
  const saved = sharedConfigSchema.parse(
    JSON.parse(await readFile(join(a.sessionRoot, 'config.json'), 'utf8'))
  );
  await rm(join(a.sessionRoot, 'config.json'));
  await actual.ensureSharedProcess({
    root: a.sessionRoot,
    config: withDefinitionOf(saved, template, 'room'),
    resuming: false,
    watcher: false,
    restart: false,
    supervision: hosts.supervision,
    startSource: null,
  });
  await startedWith(a.sessionRoot, '[]');
  await assignTo(root, config, 1, 'room', a.sessionId);
  // No grants check redefines anything here: only the move can.
  grantsNow.shape = null;
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  await hosts.start(a.sessionRoot);
  hosts.busy(a.sessionRoot, false);
  const restarted: { root: string; refs: unknown }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(async (input) => {
    restarted.push({ root: input.root, refs: input.config.execution?.skillRefs });
    return actual.ensureSharedProcess(input);
  });
  const settle = () => new Promise((resolve) => setTimeout(resolve, 600));
  const control = new WatcherControl();
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    template,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await settle();
    expect(restarted).toEqual([]);
    // Moved to a room whose deploy is another skill: it is restarted with
    // that room's, so the one on its disk is never taken for it.
    await control.place(a.sessionId, 'elsewhere');
    await eventually(() => restarted.length === 1);
    expect(restarted[0]).toEqual({
      root: a.sessionRoot,
      refs: [{ name: 'deploy', digest: digest(2) }],
    });
  } finally {
    abort.abort();
    await run;
  }
});

it('restarts a session displaced from its room and placed in another with that room’s skills', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-displaced-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const digest = (n: number) => String(n).repeat(64);
  await writeSkillIndexFile(root, {
    index: {
      skills: [
        { name: 'deploy', digest: digest(1) },
        { name: 'deploy', digest: digest(2) },
      ],
      own: [],
      rooms: { room: [0], elsewhere: [1] },
    },
  });
  const template = await withSkillIndexFile(root, config);
  const actual = await vi.importActual<typeof import('./launch')>('./launch');
  const hosts = sessionHosts();
  hosts.supervision.stop = async () => {};
  const first = await existing(root, config);
  const second = await existing(root, config);
  for (const s of [first, second]) {
    const saved = sharedConfigSchema.parse(
      JSON.parse(await readFile(join(s.sessionRoot, 'config.json'), 'utf8'))
    );
    await rm(join(s.sessionRoot, 'config.json'));
    await actual.ensureSharedProcess({
      root: s.sessionRoot,
      config: withDefinitionOf(saved, template, 'room'),
      resuming: false,
      watcher: false,
      restart: false,
      supervision: hosts.supervision,
      startSource: null,
    });
    await startedWith(s.sessionRoot, '[]');
  }
  await assignTo(root, config, 1, 'room', first.sessionId);
  grantsNow.shape = null;
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  for (const s of [first, second]) {
    await hosts.start(s.sessionRoot);
    hosts.busy(s.sessionRoot, false);
  }
  const restarted: { root: string; refs: unknown }[] = [];
  vi.mocked(ensureSharedProcess).mockImplementation(async (input) => {
    restarted.push({ root: input.root, refs: input.config.execution?.skillRefs });
    return actual.ensureSharedProcess(input);
  });
  const settle = () => new Promise((resolve) => setTimeout(resolve, 600));
  const control = new WatcherControl();
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    template,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await settle();
    expect(restarted).toEqual([]);
    // The second takes the room; the first, out of it, is then put in another.
    await control.place(second.sessionId, 'room');
    await control.place(first.sessionId, 'elsewhere');
    await eventually(() => restarted.some((r) => r.root === first.sessionRoot));
    expect(restarted.find((r) => r.root === first.sessionRoot)).toEqual({
      root: first.sessionRoot,
      refs: [{ name: 'deploy', digest: digest(2) }],
    });
  } finally {
    abort.abort();
    await run;
  }
});

it('stops the host of a session pushed out of its room once its turn ends, keeping its folder', async () => {
  const root = await mkdtemp(join(tmpdir(), 'pushed-out-'));
  roots.push(root);
  paths.root = root;
  const config = await spawning(root);
  const hosts = sessionHosts();
  const stoppedRoots: string[] = [];
  hosts.supervision.stop = async (sessionRoot: string) => {
    stoppedRoots.push(sessionRoot);
  };
  const first = await existing(root, config);
  const second = await existing(root, config);
  await assignTo(root, config, 1, 'room', first.sessionId);
  grantsNow.shape = null;
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  for (const s of [first, second]) await hosts.start(s.sessionRoot);
  // The first is mid-turn when the second takes its room; the second is idle.
  hosts.busy(first.sessionRoot, true);
  hosts.busy(second.sessionRoot, false);
  const settle = () => new Promise((resolve) => setTimeout(resolve, 600));
  const control = new WatcherControl();
  const abort = new AbortController();
  const run = runAgentHost(
    root,
    config,
    abort.signal,
    hosts.supervision,
    control,
    openSwitchStream
  );
  try {
    await eventually(() => streams.length === 1);
    await settle();
    await control.place(second.sessionId, 'room');
    await settle();
    // Its turn is not cut short, and the session now in the room runs on.
    expect(stoppedRoots).toEqual([]);

    hosts.busy(first.sessionRoot, false);
    await eventually(() => stoppedRoots.length === 1);
    expect(stoppedRoots).toEqual([first.sessionRoot]);
    // Stopped, not deleted: a room moved back to it starts it on its conversation.
    await expect(readFile(join(first.sessionRoot, 'config.json'), 'utf8')).resolves.toContain(
      first.sessionId
    );
    await settle();
    expect(stoppedRoots).toEqual([first.sessionRoot]);
  } finally {
    abort.abort();
    await run;
  }
});

describe.skipIf(process.platform === 'win32')('the owner lock on Linux outside a box', () => {
  afterEach(() => {
    judging.on = false;
  });

  /** Runs a watcher on `root` until its lock no longer holds `left`, then stops it. */
  async function takesOver(root: string, config: ReturnType<typeof watchable>, left: string) {
    const lock = join(root, 'shared-owner.lock');
    const { supervision } = sessionHosts();
    const stop = new AbortController();
    const running = runAgentHost(
      root,
      config,
      stop.signal,
      supervision,
      new WatcherControl(),
      openSwitchStream
    );
    try {
      await eventually(async () => {
        const text = await readFile(lock, 'utf8').catch(() => '');
        return text !== '' && !text.includes(left);
      });
    } finally {
      stop.abort();
      await running;
    }
  }

  async function refused(root: string, config: ReturnType<typeof watchable>) {
    const { supervision } = sessionHosts();
    await expect(
      runAgentHost(
        root,
        config,
        new AbortController().signal,
        supervision,
        new WatcherControl(),
        openSwitchStream
      )
    ).rejects.toThrow('The shared SDK watcher is already running.');
  }

  it('takes a lock naming this process with a token it never wrote', async () => {
    // A container restart gives the controller the same low id again, so the
    // earlier one's lock names this very process.
    judging.on = true;
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-linux-own-id-'));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    await writeFile(
      join(root, 'shared-owner.lock'),
      JSON.stringify({ pid: process.pid, token: 'an-earlier-process' })
    );
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    await takesOver(root, config, 'an-earlier-process');
  });

  it('takes a lock older than the process now holding its id, and leaves that process alone', async () => {
    judging.on = true;
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-linux-reused-'));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    const lock = join(root, 'shared-owner.lock');
    await writeFile(lock, JSON.stringify({ pid: process.ppid, token: 'left-four-days-ago' }));
    const fourDaysAgo = new Date(Date.now() - 4 * 24 * 3600 * 1000);
    await utimes(lock, fourDaysAgo, fourDaysAgo);
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'info').mockImplementation(() => {});
    await takesOver(root, config, 'left-four-days-ago');
    expect(() => process.kill(process.ppid, 0)).not.toThrow();
  });

  it('still refuses a current lock held by another live process', async () => {
    judging.on = true;
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-linux-live-'));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    await writeFile(
      join(root, 'shared-owner.lock'),
      JSON.stringify({ pid: process.ppid, token: 'the-parent-holds-it' })
    );
    await refused(root, config);
  });

  it('still refuses a second watcher in this process while the first runs', async () => {
    judging.on = true;
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-linux-same-process-'));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    const lock = join(root, 'shared-owner.lock');
    const { supervision } = sessionHosts();
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const first = new AbortController();
    const running = runAgentHost(
      root,
      config,
      first.signal,
      supervision,
      new WatcherControl(),
      openSwitchStream
    );
    try {
      await eventually(async () => (await readFile(lock, 'utf8').catch(() => '')) !== '');
      await refused(root, config);
    } finally {
      first.abort();
      await running;
    }
  });

  it('without the judge, as on macOS, an old lock naming a live process still refuses', async () => {
    const root = await mkdtemp(join(tmpdir(), 'shared-watch-unjudged-'));
    roots.push(root);
    paths.root = root;
    const config = await spawning(root);
    const lock = join(root, 'shared-owner.lock');
    await writeFile(lock, JSON.stringify({ pid: process.ppid, token: 'left-four-days-ago' }));
    const fourDaysAgo = new Date(Date.now() - 4 * 24 * 3600 * 1000);
    await utimes(lock, fourDaysAgo, fourDaysAgo);
    await refused(root, config);
  });
});
