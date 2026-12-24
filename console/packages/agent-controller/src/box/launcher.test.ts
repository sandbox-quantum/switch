import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  createSessionSecretsDir,
  ensureSharedProcess,
  pieceDigest,
  pieceOf,
  readPiece,
  SDK_SESSIONS_DIR_ENV,
  type SharedHostConfig,
  sharedConfigSchema,
  SKILL_INDEX_FILE,
  type SkillPiece,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DetachedRuntime } from '../detached-runtime';
import { LaunchOutcomeUnknown } from '../errors';
import { HostTickets } from '../host-tickets';
import { dataLayout } from '../paths';
import type { AgentRunner, LaunchOptions } from '../runtime';
import { buildWatcherTemplate } from '../template';
import { Launcher, type LauncherDeps, type PushOutcome, type SpawnRecorder } from './launcher';
import {
  encodeLine,
  LAUNCHER_ORDER_LINE_MAX,
  LAUNCH_SKILL_BYTES,
  LAUNCH_SKILLS_MAX,
  type LauncherReport,
  launcherReportSchema,
} from './launcher-protocol';
import { LauncherRunner } from './launcher-runner';
import { OwnerMarkers } from './owner-marker';
import type { ProcessEntry } from './owner-marker';

const X = '0fa651dd-faa3-4dda-80b8-f784b1750c95';
const Y = '148578ff-daef-412f-9ade-2f5ec48420db';
const MX = 'a'.repeat(64);
const MY = 'b'.repeat(64);

let dir: string;
let proc: string;
let sent: LauncherReport[];
/** How many writes the launcher made, each one or more lines. */
let writes: number;
let logged: [string, Record<string, string | number>][];
let launched: [string, LaunchOptions][];
let signals: [number, string][];
let closed: number;
let pushed: [string, string][];
let warmed: [string, string][];
/** The pid the fake runner "spawns" each agent's host as. */
let spawnPids: Record<string, number>;
let pushOutcome: PushOutcome;
let pushedTo: { pid: number; key: Buffer }[];
/** The fake process table: entries carry the marker in `marker`, resolved per call. */
let table: (ProcessEntry & { marker: string | null; cmd: string })[];

const root = (agentId: string) => join(dir, 'watchers', agentId);

function launcher(over: Partial<LauncherDeps> = {}): Launcher {
  let spawned: SpawnRecorder = () => {};
  const runner: AgentRunner = {
    observe: async () => ({
      alive: true,
      configured: null,
      flags: null,
      health: null,
      failure: null,
      takenOver: null,
      outdated: false,
    }),
    launch: async (agentId, _template, options) => {
      launched.push([agentId, options]);
      spawned(agentId, spawnPids[agentId] ?? 99, Buffer.alloc(32, launched.length));
    },
    stop: async () => {},
    close: async () => {},
  };
  const deps: LauncherDeps = {
    send: (lines) => {
      writes += 1;
      for (const line of lines.split('\n').filter(Boolean))
        sent.push(JSON.parse(line) as LauncherReport);
    },
    runner: (_markers, recorder) => {
      spawned = recorder;
      return runner;
    },
    credentialsPath: (agentId) => join(dir, 'agents', agentId, 'credentials.json'),
    skillStore: (agentId) => join(dir, 'agents', agentId, 'skills'),
    // This launcher is pid 2, under tini (pid 1), as on a box.
    proc: { procRoot: proc, self: 2 },
    list: async (markers, agentIds) => {
      const ownerOf = markers.matcher(agentIds);
      return table.map(({ marker, cmd: _cmd, ...entry }) => ({
        ...entry,
        owner: marker ? ownerOf(marker) : null,
      }));
    },
    signal: (pid, name) => {
      signals.push([pid, name]);
      if (name === 'SIGKILL') table = table.filter((entry) => entry.pid !== pid);
    },
    version: '0.2.0',
    bundle: 'bundle-1',
    now: () => 1_000,
    log: (event, fields) => void logged.push([event, fields]),
    pushTicket: async (agentId, ticket, host) => {
      pushed.push([agentId, ticket]);
      pushedTo.push(host);
      return pushOutcome;
    },
    probe: async (provider) => ({ status: 'authenticated', message: provider, models: [] }),
    warm: async (agentId, roomId) => void warmed.push([agentId, roomId]),
    keepLogin: async () => {},
    forgetLogin: async () => {},
    workspacesRoot: join(dir, 'workspaces'),
    dataRoot: join(dir, 'agents'),
    onClosed: () => void closed++,
    ...over,
  };
  return new Launcher(deps);
}

function process(
  pid: number,
  ppid: number,
  startTicks: number,
  marker: string | null,
  cmd: string,
  anonKiB: number
) {
  table.push({ pid, ppid, startTicks, owner: null, marker, cmd });
  mkdirSync(join(proc, String(pid)), { recursive: true });
  writeFileSync(
    join(proc, String(pid), 'smaps'),
    `00-01 rw-p 00000000 00:00 0\nAnonymous: ${anonKiB} kB\n`
  );
}

function launchOrder(
  agentId: string,
  marker: string,
  id: number,
  provider: 'claude' | 'codex' = 'claude'
) {
  return {
    kind: 'launch' as const,
    id,
    agentId,
    launchId: id,
    template: buildWatcherTemplate({
      agentId,
      provider,
      definition: {
        name: 'a',
        model: null,
        advanced_config: {},
        instructions: '',
        auto_approve: true,
        auto_mode: false,
      },
      cwd: '/data/workspaces/a',
      credentialsPath: join(dir, 'agents', agentId, 'credentials.json'),
      binaryPath: `/usr/bin/${provider}`,
    }) as unknown as Record<string, unknown>,
    marker,
    ticket: 'c'.repeat(32),
    credentials: { endpoint: 'http://127.0.0.1:1', token: 'swlr_x', hub: 'ws://127.0.0.1:1/hub' },
    restart: false,
    replaceIdentity: false,
    clearTakenOver: false,
  };
}

/**
 * Waits until the launcher has gone quiet: nothing new sent, logged or pushed
 * for 60 ms (up to 3 s), so a loaded runner can't make an order look unanswered.
 */
async function settle(): Promise<void> {
  let last = -1;
  let quietFor = 0;
  for (let waited = 0; waited < 3_000; waited += 10) {
    const now = sent.length + logged.length + pushed.length + launched.length + signals.length;
    if (now === last) {
      quietFor += 10;
      if (quietFor >= 60) return;
    } else {
      last = now;
      quietFor = 0;
    }
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}
/** Waits for the reply to order `id`, however long a loaded runner takes (up to 5 s). */
async function replied(id: number): Promise<void> {
  for (let waited = 0; waited < 5_000; waited += 10) {
    if (sent.some((report) => report.kind === 'reply' && report.id === id)) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  throw new Error(`No reply to order ${id}.`);
}
/**
 * Waits for the replies to every order in `ids`. The launcher answers an order
 * only once its work is done, so this, not a quiet spell, is what says an order
 * has been carried out on a loaded runner.
 */
async function answered(...ids: number[]): Promise<void> {
  for (const id of ids) await replied(id);
}
/** Retries `check` until it passes, however long a loaded runner takes (up to 5 s). */
async function eventually(check: () => void): Promise<void> {
  await vi.waitFor(check, { timeout: 5_000, interval: 10 });
}

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'launcher-'));
  proc = join(dir, 'proc');
  sent = [];
  writes = 0;
  logged = [];
  launched = [];
  signals = [];
  closed = 0;
  pushed = [];
  warmed = [];
  spawnPids = { [X]: 10, [Y]: 20 };
  pushOutcome = 'taken';
  pushedTo = [];
  table = [];
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

describe('Launcher', () => {
  it('says hello with a fresh boot id, then names its features, in one write', () => {
    const l = launcher();
    l.start();
    expect(sent).toEqual([
      // Exactly main's hello: a controller from before features reads it strictly.
      { kind: 'hello', version: '0.2.0', bundle: 'bundle-1', bootId: l.bootId },
      { kind: 'features', features: ['skill-pieces', 'launch-reasons'] },
    ]);
    // One write, so the controller has the features before anything its hello sets off.
    expect(writes).toBe(1);
    expect(sent.every((report) => launcherReportSchema.safeParse(report).success)).toBe(true);
    expect(l.bootId).toMatch(/^[0-9a-f]{32}$/);
  });

  it('launches an ordered host isolated, writes its credentials with no login, and hands its ticket to the host', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    await settle();
    expect(sent).toEqual([{ kind: 'reply', id: 1, ok: true }]);
    expect(launched).toEqual([
      [X, { isolation: 'isolated', restart: false, replaceIdentity: false, clearTakenOver: false }],
    ]);
    const written = JSON.parse(readFileSync(join(dir, 'agents', X, 'credentials.json'), 'utf8'));
    expect(written.providerLogin).toBeNull();
    expect(written.env.SWITCH_AGENT_ID).toBe(X);
    await eventually(() => expect(pushed).toEqual([[X, 'c'.repeat(32)]]));
    l.feed(
      Buffer.from(
        encodeLine({ kind: 'ticket', id: 9, agentId: X, launchId: 1, ticket: 'd'.repeat(32) })
      )
    );
    await answered(9);
    await eventually(() =>
      expect(pushed).toEqual([
        [X, 'c'.repeat(32)],
        [X, 'd'.repeat(32)],
      ])
    );
  });

  it('writes the controller that opens secrets into the credentials, and sweeps earlier sessions’ secret files once, at its first launch', async () => {
    vi.stubEnv(SDK_SESSIONS_DIR_ENV, join(dir, 'state', 'sdk-sessions'));
    try {
      const named = (agentId: string, marker: string, id: number) => {
        const order = launchOrder(agentId, marker, id);
        return { ...order, credentials: { ...order.credentials, controllerId: 'controller-1' } };
      };
      const left = await createSessionSecretsDir('controller-1', 'session-left');
      const l = launcher();
      l.feed(Buffer.from(encodeLine(named(X, MX, 1))));
      await answered(1);
      expect(existsSync(left)).toBe(false);
      const written = JSON.parse(readFileSync(join(dir, 'agents', X, 'credentials.json'), 'utf8'));
      expect(written.env.SWITCH_CONTROLLER_ID).toBe('controller-1');
      // A later launch sweeps nothing: the first one's sessions may be live by now.
      const live = await createSessionSecretsDir('controller-1', 'session-live');
      l.feed(Buffer.from(encodeLine(named(Y, MY, 2))));
      await answered(2);
      expect(existsSync(live)).toBe(true);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('makes a launch’s directory only inside the workspaces folder; inside the data folder it must exist', async () => {
    const l = launcher();
    const inside = join(dir, 'workspaces', 'a');
    const inData = join(dir, 'agents', 'projects', 'b');
    const outside = join(dir, 'elsewhere');
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 1), directory: inside })));
    l.feed(Buffer.from(encodeLine({ ...launchOrder(Y, MY, 2), directory: inData })));
    await answered(1, 2);
    // After the first: a newer launch of the same agent would supersede it.
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 3), directory: outside })));
    await answered(3);
    expect(existsSync(inside)).toBe(true);
    expect(existsSync(inData)).toBe(false);
    expect(existsSync(outside)).toBe(false);
    expect(launched).toHaveLength(2);
    expect(sent).toContainEqual({ kind: 'reply', id: 3, ok: false, code: 'bad_directory' });
  });

  it('prunes legacy .switch/skills in the agent folder instead of writing skills into <cwd>', async () => {
    const l = launcher();
    const folder = join(dir, 'workspaces', 'buddy');
    mkdirSync(join(folder, '.switch', 'skills', 'legacy-skill'), { recursive: true });
    writeFileSync(join(folder, '.switch', '.gitignore'), '*\n');
    const skills = [
      { name: 'switch-buddy', content: '# Router\n' },
      { name: 'switch-buddy-onboarding', content: '# Onboarding\n' },
    ];
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 1), directory: folder, skills })));
    await answered(1);
    expect(sent).toContainEqual({ kind: 'reply', id: 1, ok: true });
    expect(existsSync(join(folder, '.switch', 'skills', 'legacy-skill'))).toBe(false);
    expect(existsSync(join(folder, '.switch', 'skills', 'switch-buddy-onboarding'))).toBe(false);
  });

  it('refuses a launch whose skills are past Core’s limits, before anything starts', async () => {
    const l = launcher();
    const folder = join(dir, 'workspaces', 'big');
    const tooMany = Array.from({ length: LAUNCH_SKILLS_MAX + 1 }, (_, n) => ({
      name: `s${n}`,
      content: 'x',
    }));
    const tooBig = [{ name: 'big', content: 'x'.repeat(LAUNCH_SKILL_BYTES + 1) }];
    const badName = [{ name: '../escape', content: 'x' }];
    for (const [id, skills] of [
      [1, tooMany],
      [2, tooBig],
      [3, badName],
    ] as const)
      l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, id), directory: folder, skills })));
    await eventually(() =>
      expect(logged.filter(([what]) => what === 'refused_order')).toHaveLength(3)
    );
    expect(launched).toEqual([]);
    expect(existsSync(join(folder, '.switch'))).toBe(false);
  });

  it('reads a launch at its largest: every skill at Core’s limit', async () => {
    const l = launcher();
    const folder = join(dir, 'workspaces', 'full');
    const skills = Array.from({ length: LAUNCH_SKILLS_MAX }, (_, n) => ({
      name: `s${n}`,
      content: 'x'.repeat(LAUNCH_SKILL_BYTES),
    }));
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 1), directory: folder, skills })));
    await answered(1);
    expect(sent).toContainEqual({ kind: 'reply', id: 1, ok: true });
    expect(existsSync(join(folder, '.switch'))).toBe(false);
  });

  it('warms a room through the host, only for an agent it launched', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine({ kind: 'warm', id: 1, agentId: X, roomId: '!r:x' })));
    await answered(1);
    expect(sent).toEqual([{ kind: 'reply', id: 1, ok: false, code: 'unknown_agent' }]);
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 2))));
    await answered(2);
    await settle();
    sent = [];
    l.feed(Buffer.from(encodeLine({ kind: 'warm', id: 3, agentId: X, roomId: '!r:x' })));
    await answered(3);
    expect(warmed).toEqual([[X, '!r:x']]);
    expect(sent).toEqual([{ kind: 'reply', id: 3, ok: true }]);
  });

  it('refuses a bad template, and logs an order it cannot read by code only', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 2), template: { nope: true } })));
    l.feed(Buffer.from('{"kind":"exec","cmd":"id"}\n'));
    await answered(2);
    await eventually(() => expect(logged).toHaveLength(1));
    expect(sent).toEqual([{ kind: 'reply', id: 2, ok: false, code: 'bad_template' }]);
    expect(launched).toEqual([]);
    expect(logged).toEqual([['refused_order', { reason: 'bad_shape' }]]);
  });

  it('measures by first sight: a tool under X carrying Y’s marker counts to X; a stray with Y’s marker is disputed for Y', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1)) + encodeLine(launchOrder(Y, MY, 2))));
    await answered(1, 2);
    process(10, 2, 100, MX, `node bundle.mjs ${root(X)} --watch`, 1000); // X's host
    process(11, 10, 110, MX, 'claude', 2000); // X's tool
    process(12, 10, 120, MY, 'sneaky', 4000); // under X, carrying Y's marker
    process(20, 2, 105, MY, `node bundle.mjs ${root(Y)} --watch`, 500); // Y's host
    process(30, 1, 130, MY, 'stray', 8000); // first seen outside every tree
    sent = [];
    await l.measure();
    expect(sent).toEqual([
      {
        kind: 'measure',
        at: 1_000,
        agents: {
          [X]: { bytes: (1000 + 2000 + 4000) * 1024, processes: 3, disputedBytes: 0 },
          [Y]: { bytes: (500 + 8000) * 1024, processes: 2, disputedBytes: 8000 * 1024 },
        },
        strangers: { processes: 0, bytes: 0, ended: 0 },
      },
    ]);
  });

  it("ends X's tree, its Y-marked tool included, and never Y's host (C8a)", async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1)) + encodeLine(launchOrder(Y, MY, 2))));
    await replied(1);
    await replied(2);
    process(10, 2, 100, MX, `node bundle.mjs ${root(X)}`, 1);
    process(12, 10, 120, MY, 'sneaky', 1);
    process(20, 2, 105, MY, `node bundle.mjs ${root(Y)}`, 1);
    sent = [];
    signals = [];
    l.feed(Buffer.from(encodeLine({ kind: 'sweep', id: 8, agentId: X })));
    await replied(8);
    expect(
      signals
        .filter(([, name]) => name === 'SIGKILL')
        .map(([pid]) => pid)
        .sort((a, b) => a - b)
    ).toEqual([10, 12]);
    expect(table.map((entry) => entry.pid)).toEqual([20]);
    expect(sent.at(-1)).toMatchObject({ kind: 'reply', id: 8, ok: true, counts: { signalled: 2 } });
  });

  it('reports a host that exited, and never starts one itself; once closed it sends nothing', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 3))));
    await answered(3);
    await settle();
    sent = [];
    l.hostExited(X, 'gone');
    expect(sent).toEqual([{ kind: 'exited', agentId: X, launchId: 3, reason: 'gone' }]);
    expect(launched).toHaveLength(1);
    l.close();
    l.hostExited(X, 'gone');
    expect(closed).toBe(1);
    expect(sent).toHaveLength(1);
  });
});

describe('Launcher: spawn and file safety', () => {
  it('takes as the host only the process it spawned, by pid and start time, never an older marked one', async () => {
    const l = launcher();
    // An older process carrying X's marker and naming X's root: the old guess would take it.
    process(5, 1, 50, MX, `node bundle.mjs ${root(X)} --watch`, 1);
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    process(10, 2, 100, MX, `node bundle.mjs ${root(X)} --watch`, 1); // the spawned host
    process(11, 10, 110, MX, 'tool', 1);
    sent = [];
    await l.measure();
    // The spawned host's tree is X's own; only the impostor (X's marker, outside it) is disputed.
    expect(sent.at(-1)).toMatchObject({
      kind: 'measure',
      agents: { [X]: { bytes: 3 * 1024, processes: 3, disputedBytes: 1024 } },
    });
  });

  it('never takes a reused pid for the host: the first sighting must be this launcher’s own child', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    process(10, 7, 100, MX, 'not ours', 1); // pid 10, but its parent isn't the launcher
    sent = [];
    await l.measure();
    // Not the host: counted only as a disputed process with X's marker.
    expect(sent.at(-1)).toMatchObject({
      kind: 'measure',
      agents: { [X]: { bytes: 1024, processes: 1, disputedBytes: 1024 } },
    });
  });

  it('ends a stranger seen in two scans in a row, counts its bytes to the box, and says so once', async () => {
    const l = launcher();
    process(1, 0, 1, null, 'tini', 1); // never a stranger
    process(40, 1, 400, null, 'stray', 300);
    sent = [];
    await l.measure();
    expect(sent.at(-1)).toMatchObject({ strangers: { processes: 1, bytes: 300 * 1024, ended: 0 } });
    expect(signals).toEqual([]);
    await l.measure();
    expect(signals).toEqual([[40, 'SIGKILL']]);
    expect(sent.at(-1)).toMatchObject({ strangers: { processes: 1, ended: 1 } });
    expect(logged.filter(([event]) => event === 'stranger_ended')).toEqual([
      ['stranger_ended', { pid: 40, ended: 1 }],
    ]);
  });

  it('never ends what it runs itself, such as a sign-in check and the CLI that check starts', async () => {
    const l = launcher();
    process(1, 0, 1, null, 'tini', 1);
    process(2, 1, 2, null, 'node switch-agent-controller launcher', 50); // the launcher itself, under tini
    process(60, 2, 600, null, 'node shared-host.mjs --probe cursor', 200); // the launcher's own child
    process(61, 60, 610, null, 'agent about', 100); // the CLI the check runs
    process(40, 1, 400, null, 'stray', 300); // an orphan, reparented to tini
    sent = [];
    await l.measure();
    await l.measure();
    expect(signals).toEqual([[40, 'SIGKILL']]);
    // Counted to the box all the same (never tini or the launcher itself).
    expect(sent.at(-1)).toMatchObject({ strangers: { processes: 3, ended: 1 } });
  });

  it('ends a host that does not confirm its push key in time, and reports it for the controller to relaunch', async () => {
    pushOutcome = 'not_taken';
    const l = launcher({ confirmMs: 30 });
    process(10, 2, 100, MX, 'host', 1); // the host the launch spawns, as pid 10
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    await eventually(() => expect(pushedTo[0]).toEqual({ pid: 10, key: Buffer.alloc(32, 1) }));
    await eventually(() => {
      expect(signals).toContainEqual([10, 'SIGKILL']);
      expect(sent.at(-1)).toEqual({
        kind: 'exited',
        agentId: X,
        launchId: 1,
        reason: 'unconfirmed',
      });
    });
  });

  it('a confirmed host is left alone', async () => {
    const l = launcher({ confirmMs: 30 });
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 80));
    expect(sent.filter((report) => report.kind === 'exited')).toEqual([]);
  });

  it('pushes nothing to a control port not the host’s own, and ends the host', async () => {
    pushOutcome = 'wrong_port';
    const l = launcher();
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    await eventually(() =>
      expect(sent.at(-1)).toEqual({
        kind: 'exited',
        agentId: X,
        launchId: 1,
        reason: 'wrong_port',
      })
    );
  });

  it('hands a ticket only to a host it spawned', async () => {
    const l = launcher();
    l.feed(
      Buffer.from(
        encodeLine({ kind: 'ticket', id: 1, agentId: X, launchId: 1, ticket: 'd'.repeat(32) })
      )
    );
    await answered(1);
    expect(pushed).toEqual([]);
    expect(logged).toContainEqual(['ticket_no_host', { agentId: X }]);
  });
});

describe('Launcher: operator exec on test boxes', () => {
  function execTree() {
    process(1, 0, 1, null, 'tini', 1);
    process(50, 0, 500, null, 'sh', 100); // the runtime's exec
    process(51, 50, 510, null, 'ps', 200); // and what it runs
    writeFileSync(join(proc, '50', 'comm'), 'sh\n');
  }

  it('leaves an exec’d shell and its child running with the setting on, counts them, and says so once', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine({ kind: 'settings', id: 1, operatorExec: true })));
    await answered(1);
    execTree();
    sent = [];
    await l.measure();
    await l.measure();
    expect(signals).toEqual([]);
    expect(sent.at(-1)).toMatchObject({
      strangers: { processes: 0 },
      operator: { processes: 2, bytes: 300 * 1024 },
    });
    expect(logged.filter(([event]) => event === 'operator_exec')).toEqual([
      ['operator_exec', { pid: 50, command: 'sh' }],
    ]);
  });

  it('ends the same tree as strangers with the setting off', async () => {
    const l = launcher();
    execTree();
    await l.measure();
    await l.measure();
    expect(signals.map(([pid]) => pid).sort((a, b) => a - b)).toEqual([50, 51]);
  });
});

describe('Launcher: other requests', () => {
  it('refuses a working directory outside the agents’ folders, before anything starts', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 1), directory: '/etc' })));
    await answered(1);
    expect(sent).toEqual([{ kind: 'reply', id: 1, ok: false, code: 'bad_directory' }]);
    expect(launched).toEqual([]);
  });

  it('answers observe with only what the controller acts on', async () => {
    const l = launcher();
    l.feed(Buffer.from(encodeLine({ kind: 'observe', id: 1, agentId: X })));
    await answered(1);
    expect(sent).toEqual([
      {
        kind: 'reply',
        id: 1,
        ok: true,
        observation: { alive: true, health: null, failure: null, outdated: false },
      },
    ]);
  });

  it('says what is wrong with the config and the index only when asked', async () => {
    const l = launcher({
      runner: () => ({
        observe: async () => ({
          alive: true,
          configured: null,
          flags: null,
          health: null,
          failure: null,
          takenOver: null,
          outdated: false,
          configProblem: 'damaged',
          skillIndex: 'missing',
        }),
        launch: async () => {},
        stop: async () => {},
        close: async () => {},
      }),
    });
    l.feed(Buffer.from(encodeLine({ kind: 'observe', id: 1, agentId: X, extras: true })));
    l.feed(Buffer.from(encodeLine({ kind: 'observe', id: 2, agentId: X })));
    await answered(1, 2);
    expect(sent).toContainEqual({
      kind: 'reply',
      id: 1,
      ok: true,
      observation: {
        alive: true,
        health: null,
        failure: null,
        outdated: false,
        configProblem: 'damaged',
        skillIndex: 'missing',
      },
    });
    expect(sent).toContainEqual({
      kind: 'reply',
      id: 2,
      ok: true,
      observation: { alive: true, health: null, failure: null, outdated: false },
    });
  });

  it('runs a probe here with the gateway’s probe environment', async () => {
    const l = launcher();
    l.feed(
      Buffer.from(
        encodeLine({
          kind: 'probe',
          id: 1,
          provider: 'claude',
          binaryPath: '/usr/bin/claude',
          env: { ANTHROPIC_BASE_URL: 'http://127.0.0.1:1', ANTHROPIC_AUTH_TOKEN: 'swpg_x' },
        })
      )
    );
    await answered(1);
    expect(sent).toEqual([
      {
        kind: 'reply',
        id: 1,
        ok: true,
        readiness: { status: 'authenticated', message: 'claude', models: [] },
      },
    ]);
  });
});

describe('a login kept in the agents’ home', () => {
  it('hands a Cursor login’s files to the agents’ home and answers ok', async () => {
    const kept: [string, Record<string, string>][] = [];
    const l = launcher({ keepLogin: async (provider, files) => void kept.push([provider, files]) });
    const files = { '.config/cursor/auth.json': '{"accessToken":"a"}' };
    l.feed(Buffer.from(encodeLine({ kind: 'keep-login', id: 2, provider: 'cursor', files })));
    await answered(2);
    expect(kept).toEqual([['cursor', files]]);
    expect(sent).toEqual([{ kind: 'reply', id: 2, ok: true }]);
  });

  it('answers failed when the files could not be written', async () => {
    const l = launcher({
      keepLogin: async () => {
        throw new Error('Not a cursor login file: ../x');
      },
    });
    l.feed(
      Buffer.from(
        encodeLine({ kind: 'keep-login', id: 3, provider: 'cursor', files: { '../x': 'y' } })
      )
    );
    await answered(3);
    expect(sent).toEqual([{ kind: 'reply', id: 3, ok: false, code: 'failed' }]);
  });

  it('signs Cursor out by removing its files from the agents’ home, and answers ok', async () => {
    const forgot: string[] = [];
    const l = launcher({ forgetLogin: async (provider) => void forgot.push(provider) });
    l.feed(Buffer.from(encodeLine({ kind: 'forget-login', id: 4, provider: 'cursor' })));
    await answered(4);
    expect(forgot).toEqual(['cursor']);
    expect(sent).toEqual([{ kind: 'reply', id: 4, ok: true }]);
  });
});

describe('the agents’ disk', () => {
  it('measures its own data folder (the agents’ volume) and answers with numbers only', async () => {
    const asked: string[] = [];
    const l = launcher({
      statfs: async (path) => {
        asked.push(path);
        return { bavail: 3_000_000, blocks: 3_840_000, bsize: 4096 };
      },
    });
    l.feed(Buffer.from(encodeLine({ kind: 'disk', id: 4 })));
    await answered(4);
    expect(asked).toEqual([join(dir, 'agents')]);
    expect(sent).toEqual([
      { kind: 'reply', id: 4, ok: true, disk: { free: 12_288_000_000, total: 15_728_640_000 } },
    ]);
  });

  it('never says more is free than the disk holds', async () => {
    const l = launcher({ statfs: async () => ({ bavail: 10, blocks: 5, bsize: 1 }) });
    l.feed(Buffer.from(encodeLine({ kind: 'disk', id: 1 })));
    await answered(1);
    expect(sent).toEqual([{ kind: 'reply', id: 1, ok: true, disk: { free: 5, total: 5 } }]);
  });

  it('fails, with a code only, when there is no data folder or it can’t be measured', async () => {
    launcher({ dataRoot: undefined }).feed(Buffer.from(encodeLine({ kind: 'disk', id: 1 })));
    launcher({
      statfs: async () => {
        throw new Error('EACCES: /data/agents secret-path');
      },
    }).feed(Buffer.from(encodeLine({ kind: 'disk', id: 2 })));
    await answered(1, 2);
    expect(sent).toEqual([
      { kind: 'reply', id: 1, ok: false, code: 'failed' },
      { kind: 'reply', id: 2, ok: false, code: 'failed' },
    ]);
    expect(JSON.stringify(logged)).not.toContain('secret-path');
  });
});

describe('Launcher.checkHosts', () => {
  it('reports a host that died once, not one stopped on order, and never starts either', async () => {
    let alive = true;
    const l = launcher({
      runner: (_markers, recorder) => ({
        observe: async () => ({
          alive,
          configured: null,
          flags: null,
          health: null,
          failure: null,
          takenOver: null,
          outdated: false,
        }),
        launch: async (agentId, _t, options) => {
          launched.push([agentId, options]);
          recorder(agentId, spawnPids[agentId]!, Buffer.alloc(32, 1));
        },
        stop: async () => {},
        close: async () => {},
      }),
    });
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1)) + encodeLine(launchOrder(Y, MY, 2))));
    await answered(1, 2);
    await l.checkHosts(); // both seen alive
    l.feed(Buffer.from(encodeLine({ kind: 'stop', id: 3, agentId: Y, wait: true, asked: true })));
    await answered(3);
    sent = [];
    alive = false;
    await l.checkHosts();
    await l.checkHosts();
    expect(sent).toEqual([{ kind: 'exited', agentId: X, launchId: 1, reason: 'gone' }]);
    expect(launched).toHaveLength(2);
  });
});

describe('skills as pieces, through real launcher orders', () => {
  /** A runner whose orders go over a real line to a real launcher, and come back as it replies. */
  const throughLine = (l: Launcher) => {
    let next = 100;
    return new LauncherRunner({
      link: {
        order: async (order) => {
          const id = next++;
          const line = encodeLine({ ...order, id } as never);
          expect(Buffer.byteLength(line)).toBeLessThanOrEqual(LAUNCHER_ORDER_LINE_MAX);
          l.feed(Buffer.from(line));
          await answered(id);
          return sent.find((report) => report.kind === 'reply' && report.id === id) as never;
        },
      },
      tickets: new HostTickets(),
      markers: new OwnerMarkers(Buffer.alloc(32, 7)),
      credentials: () => null,
      now: () => 1,
    });
  };
  /** Text a JSON line would escape at every turn: quotes, backslashes, controls, newlines. */
  const hostile = (size: number, seed: number) => {
    const alphabet = ['"', '\\', '\n', '\u0001', '\u001f', 'é', '😀', '\u2028', 'a'];
    const parts: string[] = [];
    let bytes = 0;
    for (let at = 0; bytes < size - 8; at++) {
      const char = alphabet[(at * 7 + seed) % alphabet.length]!;
      parts.push(char);
      bytes += Buffer.byteLength(char);
    }
    return parts.join('');
  };

  it('writes 16 skills at the per-skill limit and one at the ceiling, each byte for byte', async () => {
    const l = launcher();
    const store = throughLine(l).pieceStore(X);
    const pieces: SkillPiece[] = [];
    for (let at = 0; at < 16; at++)
      pieces.push(
        pieceOf(
          at % 2 === 0
            ? { name: `plain-${at}`, content: 'p'.repeat(256 * 1024 - 64) }
            : {
                name: `hostile-${at}`,
                content: hostile(128 * 1024, at),
                files: { 'notes/ünï.md': hostile(128 * 1024 - 64, at + 1) },
              }
        )
      );
    pieces.push(pieceOf({ name: 'ceiling', content: hostile(1024 * 1024 - 64, 99) }));
    for (const piece of pieces) await store.write(piece);
    for (const piece of pieces)
      expect((await readPiece(join(dir, 'agents', X, 'skills', piece.digest), piece))?.digest).toBe(
        piece.digest
      );
    expect(await store.present(pieces)).toEqual(new Set(pieces.map((piece) => piece.digest)));
  });

  it('refuses a piece that is not the one its digest names, and writes nothing', async () => {
    const l = launcher();
    const store = throughLine(l).pieceStore(X);
    const piece = pieceOf({ name: 'runbook', content: '# Runbook\n' });
    const forged = { ...piece, files: new Map([['SKILL.md', Buffer.from('# Something else\n')]]) };
    await expect(store.write(forged)).rejects.toThrow('did not write the skill runbook');
    expect(await store.present([piece])).toEqual(new Set());
  });

  it('refuses a piece with a path that leaves its folder, even when its digest matches', async () => {
    const l = launcher();
    const store = throughLine(l).pieceStore(X);
    const files = new Map([
      ['SKILL.md', Buffer.from('# Runbook\n')],
      ['../../escape.md', Buffer.from('out')],
    ]);
    const hostilePiece = { name: 'runbook', digest: pieceDigest('runbook', files), files };
    await expect(store.write(hostilePiece)).rejects.toThrow('did not write the skill runbook');
    expect(existsSync(join(dir, 'agents', X, 'escape.md'))).toBe(false);
    expect(existsSync(join(dir, 'agents', 'escape.md'))).toBe(false);
    expect(await store.present([hostilePiece])).toEqual(new Set());
  });

  it('says which index the agent’s config was last written with, or none', async () => {
    const l = launcher();
    const store = throughLine(l).pieceStore(X);
    expect(await store.written()).toBeNull();
    const index = { skills: [{ name: 'runbook', digest: 'a'.repeat(64) }], own: [0] };
    mkdirSync(join(dir, 'agents', X), { recursive: true });
    writeFileSync(join(dir, 'agents', X, SKILL_INDEX_FILE), JSON.stringify({ index }));
    expect(await store.written()).toEqual(index);
  });

  it('keeps only the pieces it is told to', async () => {
    const l = launcher();
    const store = throughLine(l).pieceStore(X);
    const one = pieceOf({ name: 'one', content: '# One\n' });
    const two = pieceOf({ name: 'two', content: '# Two\n' });
    await store.write(one);
    await store.write(two);
    await store.prune(new Set([two.digest]));
    expect(await store.present([one, two])).toEqual(new Set([two.digest]));
  });
});

describe('a launch held up and overtaken', () => {
  const runnerWith = (launch: AgentRunner['launch']) => ({
    runner: ((_markers, recorder) => ({
      observe: async () => ({
        alive: true,
        configured: null,
        flags: null,
        health: null,
        failure: null,
        takenOver: null,
        outdated: false,
      }),
      launch: async (agentId: string, template: never, options: LaunchOptions) => {
        await launch(agentId, template, options);
        recorder(agentId, 99, Buffer.alloc(32, 1));
      },
      stop: async () => {},
      close: async () => {},
    })) as LauncherDeps['runner'],
  });

  it('starts nothing for a launch a newer one overtook before it wrote anything', async () => {
    const started: string[] = [];
    const l = launcher(
      runnerWith(async (_agentId, template) => void started.push(template.start.input.cwd))
    );
    const older = { ...launchOrder(X, MX, 1), directory: join(dir, 'workspaces', 'older') };
    const newer = { ...launchOrder(X, MX, 2), directory: join(dir, 'workspaces', 'newer') };
    l.feed(Buffer.from(encodeLine(older) + encodeLine(newer)));
    await answered(1, 2);
    expect(sent).toContainEqual({ kind: 'reply', id: 1, ok: false, code: 'failed' });
    expect(sent).toContainEqual({ kind: 'reply', id: 2, ok: true });
    expect(started).toHaveLength(1);
    // An order older than the newest is refused outright.
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 3), launchId: 0 })));
    await answered(3);
    expect(sent).toContainEqual({ kind: 'reply', id: 3, ok: false, code: 'failed' });
    expect(started).toHaveLength(1);
  });

  it('runs one launch of an agent at a time: a newer one waits for the one under way', async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    const events: string[] = [];
    let calls = 0;
    const l = launcher(
      runnerWith(async () => {
        const call = ++calls;
        events.push(`start ${call}`);
        if (call === 1) await held;
        events.push(`end ${call}`);
      })
    );
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await eventually(() => expect(events).toEqual(['start 1']));
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 2))));
    await settle();
    expect(events).toEqual(['start 1']);
    release();
    await answered(1, 2);
    expect(events).toEqual(['start 1', 'end 1', 'start 2', 'end 2']);
  });
});

describe('an agent whose provider changed, launched with the launcher’s own runtime', () => {
  // The launcher's real runtime and the shared host's own launch, with a
  // stand-in for the supervisor it would spawn.
  let starts: string[];
  const realRunner = (): Partial<LauncherDeps> => ({
    runner: () =>
      new DetachedRuntime({
        layout: dataLayout(dir),
        bundlePath: join(dir, 'bundle.mjs'),
        box: true,
        start: async (_agentId, stateRoot, templatePath) => {
          await ensureSharedProcess({
            root: stateRoot,
            config: sharedConfigSchema.parse(JSON.parse(readFileSync(templatePath, 'utf8'))),
            resuming: false,
            watcher: true,
            restart: false,
            startSource: null,
            supervision: {
              build: 'test',
              links: null,
              start: async ({ configPath }) => {
                const saved = JSON.parse(readFileSync(configPath, 'utf8')) as SharedHostConfig;
                starts.push(saved.start.provider);
              },
              stop: async () => {},
            },
          });
        },
      }),
  });
  beforeEach(() => (starts = []));
  const savedProvider = () =>
    (JSON.parse(readFileSync(join(root(X), 'config.json'), 'utf8')) as SharedHostConfig).start
      .provider;

  // A Cloud controller can't see the saved config through the launcher
  // (`configured` is always null there), so it orders a provider change with
  // `replaceIdentity: false`, as it orders any other change.
  it('starts the agent on its new provider when its saved config names the old one', async () => {
    const l = launcher(realRunner());
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1, 'codex'))));
    await answered(1);
    expect(sent).toContainEqual({ kind: 'reply', id: 1, ok: true });
    expect(savedProvider()).toBe('codex');

    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 2, 'claude'))));
    await answered(2);
    expect(sent).toContainEqual({ kind: 'reply', id: 2, ok: true });
    expect(savedProvider()).toBe('claude');
    expect(starts).toEqual(['codex', 'claude']);
  });
  it('says why a launch failed when asked for reasons, and only `failed` when not', async () => {
    // A saved config of another agent: never started over, whatever the order says.
    const l = launcher(realRunner());
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 1))));
    await answered(1);
    const saved = JSON.parse(
      readFileSync(join(root(X), 'config.json'), 'utf8')
    ) as SharedHostConfig;
    writeFileSync(
      join(root(X), 'config.json'),
      JSON.stringify({ ...saved, session: { ...saved.session, agentId: Y } })
    );
    l.feed(Buffer.from(encodeLine(launchOrder(X, MX, 2))));
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 3), reasons: true })));
    await answered(2, 3);
    expect(sent).toContainEqual({ kind: 'reply', id: 2, ok: false, code: 'failed' });
    expect(sent).toContainEqual({ kind: 'reply', id: 3, ok: false, code: 'host_identity_changed' });
    // Its log line names the code, never the error's words.
    expect(logged).toContainEqual([
      'order_failed',
      { kind: 'launch', agentId: X, code: 'host_identity_changed' },
    ]);
    expect(starts).toEqual(['claude']);
  });

  it('answers launch_failed for any other failure', async () => {
    const l = launcher({
      runner: () => ({
        observe: async () => {
          throw new Error('unreadable');
        },
        launch: async () => {
          throw new Error('disk full');
        },
        stop: async () => {},
        close: async () => {},
      }),
    });
    l.feed(Buffer.from(encodeLine({ ...launchOrder(X, MX, 1), reasons: true })));
    await answered(1);
    expect(sent).toContainEqual({ kind: 'reply', id: 1, ok: false, code: 'launch_failed' });
    expect(logged).toContainEqual(['identity_unread', { agentId: X }]);
  });
});

describe('a launch the controller stopped waiting for', () => {
  it('lands late, then the retry, with a newer id, waits for it and lands over it', async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    const landed: string[] = [];
    let entered = 0;
    const l = launcher({
      runner: ((_markers: unknown, recorder: SpawnRecorder) => ({
        observe: async () => ({
          alive: true,
          configured: null,
          flags: null,
          health: null,
          failure: null,
          takenOver: null,
          outdated: false,
        }),
        launch: async (agentId: string, template: { start: { input: { cwd: string } } }) => {
          entered += 1;
          if (template.start.input.cwd.endsWith('slow')) await held;
          landed.push(template.start.input.cwd.split('/').at(-1)!);
          recorder(agentId, 99, Buffer.alloc(32, landed.length));
        },
        stop: async () => {},
        close: async () => {},
      })) as unknown as LauncherDeps['runner'],
    });
    let next = 200;
    const runner = new LauncherRunner({
      link: {
        order: async (order) => {
          const id = next++;
          l.feed(Buffer.from(encodeLine({ ...order, id } as never)));
          // The first launch: the controller stops waiting before the launcher is done.
          if (order.kind === 'launch' && id === 200)
            return { kind: 'reply', id, ok: false, code: 'timed_out' } as never;
          await answered(id);
          return sent.find((r) => r.kind === 'reply' && r.id === id) as never;
        },
      },
      tickets: new HostTickets(),
      markers: new OwnerMarkers(Buffer.alloc(32, 7)),
      credentials: () => ({
        endpoint: 'http://127.0.0.1:1',
        token: 'swlr_x',
        hub: 'ws://127.0.0.1:1/hub',
        providerLogin: null,
      }),
      now: () => 1,
    });
    const template = () =>
      launchOrder(X, MX, 1).template as unknown as Parameters<typeof runner.launch>[1] & {
        start: { input: { cwd: string } };
      };
    const slow = structuredClone(template());
    slow.start.input.cwd = join(dir, 'workspaces', 'slow');
    const retry = structuredClone(template());
    retry.start.input.cwd = join(dir, 'workspaces', 'retry');
    const options = {
      isolation: 'isolated' as const,
      restart: false,
      replaceIdentity: false,
      clearTakenOver: false,
    };
    // Counted as unknown at the controller, not failed.
    await expect(runner.launch(X, slow, options)).rejects.toBeInstanceOf(LaunchOutcomeUnknown);
    // Past every check, it is writing when the retry comes.
    await eventually(() => expect(entered).toBe(1));
    const again = runner.launch(X, retry, options);
    await settle();
    // The retry waits for the slow one; once that lands, the retry lands over it.
    expect(landed).toEqual([]);
    release();
    await again;
    expect(landed).toEqual(['slow', 'retry']);
  });
});
