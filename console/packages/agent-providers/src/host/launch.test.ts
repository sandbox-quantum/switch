import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import {
  chmod,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rm,
  stat,
  utimes,
  writeFile,
} from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  detachedSupervision,
  ensureSharedProcess,
  inProcessSupervision,
  liveSupervisor,
  SDK_SESSIONS_DIR_ENV,
  sharedSessionRoot,
  sharedSessionsBase,
} from './launch';
import type * as ownerJudgeModule from './owner-judge';
import { killProcessTree } from './process-fence';
import { SessionLinks } from './session-channel';
import { owedSessionStart, type HostStartSource } from './session-start';
import { sharedConfigSchema, type SharedHostConfig } from './shared-config';
import { SKILL_INDEX_FILE, withSkillIndexFile, writeSkillIndexFile } from './skill-index-file';

if (process.platform === 'win32') vi.setConfig({ testTimeout: 60_000 });

/**
 * Whether saved ids are judged as on Linux outside a box (`ownerJudge`). Off,
 * they are not, as on macOS, whatever this runs on.
 */
const judging = vi.hoisted(() => ({ on: false }));
vi.mock('./owner-judge', async (importOriginal) => {
  const actual = await importOriginal<typeof ownerJudgeModule>();
  return { ...actual, ownerJudge: () => actual.ownerJudge(judging.on ? 'linux' : 'darwin') };
});

/**
 * Script for a stand-in host that runs `then` when asked to stop, as a real
 * one does: on SIGTERM, or on Windows when its stop file appears in `root`.
 */
function onStop(root: string, then: string): string {
  return `{
    const stop = () => { ${then} };
    process.on('SIGTERM', stop);
    const file = require('node:path').join(${JSON.stringify(root)}, '.stop-' + process.pid);
    const poll = setInterval(() => {
      if (require('node:fs').existsSync(file)) { clearInterval(poll); stop(); }
    }, 50);
  }`;
}

/** Ends what a test started, the process and what it started. */
async function cleanUp(pid: number | undefined): Promise<void> {
  if (!pid) return;
  try {
    if (process.platform === 'win32') await killProcessTree(pid);
    else process.kill(-pid, 'SIGKILL');
  } catch {}
}

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});
async function fixture() {
  const root = await mkdtemp(join(tmpdir(), 'shared-launch-'));
  roots.push(root);
  const config: SharedHostConfig = {
    session: {
      sessionId: 'session',
      agentId: 'agent',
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
        sessionId: 'session',
        cwd: root,
        runtimeMode: 'approval-required',
        env: {},
        mcpServers: {},
      },
    },
  };
  const entrypoint = join(root, 'worker.cjs');
  return {
    root,
    config,
    entrypoint,
    resuming: true,
    watcher: false,
    restart: true,
    supervision: detachedSupervision(entrypoint),
    startSource: null as HostStartSource | null,
  };
}
describe('sharedSessionsBase', () => {
  afterEach(() => {
    delete process.env[SDK_SESSIONS_DIR_ENV];
  });

  it("keeps session state in the folder an agent controller names, and in the user's otherwise", () => {
    expect(sharedSessionsBase()).toBe(join(homedir(), '.local', 'state', 'switch', 'sdk-sessions'));
    process.env.SWITCH_SDK_SESSIONS_DIR = join(tmpdir(), 'controller', 'sdk-sessions');
    expect(sharedSessionsBase()).toBe(join(tmpdir(), 'controller', 'sdk-sessions'));
    expect(sharedSessionRoot('session')).toBe(
      join(
        tmpdir(),
        'controller',
        'sdk-sessions',
        createHash('sha256').update('session').digest('hex')
      )
    );
  });

  it('refuses a relative folder', () => {
    process.env.SWITCH_SDK_SESSIONS_DIR = 'sdk-sessions';
    expect(() => sharedSessionsBase()).toThrow('must be an absolute path');
  });
});

it('refuses to replace missing conversation state with a fresh session', async () => {
  await expect(ensureSharedProcess(await fixture())).rejects.toThrow('no saved SDK conversation');
});
it.skipIf(process.platform === 'win32')(
  'tightens a session root an earlier build left open before using it',
  async () => {
    const input = await fixture();
    await chmod(input.root, 0o755);
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    try {
      await expect(ensureSharedProcess(input)).rejects.toThrow('no saved SDK conversation');
    } finally {
      warn.mockRestore();
    }
    expect((await stat(input.root)).mode & 0o777).toBe(0o700);
  }
);
it('waits for the old owner to exit before starting its replacement', async () => {
  const input = await fixture();
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await writeFile(
    input.entrypoint,
    `const fs=require('node:fs');fs.appendFileSync(process.argv[2]+'/trace','new\\n');`
  );
  const old = spawn(
    process.execPath,
    [
      '-e',
      `const fs=require('node:fs');const root=process.argv[1];fs.writeFileSync(root+'/shared-owner.lock',JSON.stringify({pid:process.pid}));${onStop(input.root, "setTimeout(()=>{fs.appendFileSync(root+'/trace','old-stopped\\n');process.exit(0)},200)")};console.log('ready');setInterval(()=>{},1000);`,
      input.root,
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] }
  );
  try {
    await once(old.stdout!, 'data');
    const exit = once(old, 'exit');
    await ensureSharedProcess(input);
    await exit;
    await expect
      .poll(async () => readFile(join(input.root, 'trace'), 'utf8'))
      .toBe('old-stopped\nnew\n');
    expect(JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8')).session).toEqual(
      input.config.session
    );
  } finally {
    if (old.exitCode === null) old.kill('SIGKILL');
  }
});

it('refreshes renamed agent configuration without changing the saved session', async () => {
  const input = await fixture();
  input.restart = false;
  input.config.start.input.agentName = 'old-name';
  input.config.roomConnection = { connectionId: 'connection' };
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await mkdir(join(input.root, 'supervisor'));
  await writeFile(
    join(input.root, 'supervisor', 'owner.json'),
    JSON.stringify({ pid: process.pid, build: input.supervision.build })
  );
  input.config = structuredClone(input.config);
  input.config.start.input.agentName = 'new-name';
  input.config.session.hostId = 'proposed-new-host';
  input.config.roomConnection = { connectionId: 'new-connection' };
  expect(await ensureSharedProcess(input)).toEqual({ created: false });
  const saved = JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8'));
  expect(saved.start.input.agentName).toBe('new-name');
  expect(saved.session.hostId).toBe('host');
  expect(saved.roomConnection).toEqual({ connectionId: 'new-connection' });
});

it("marks a session folder with whose it is, so removing the agent needn't read its config", async () => {
  const input = await fixture();
  input.restart = false;
  input.config.execution = {
    credentialsPath: '/data/agents/agent/credentials.json',
    inheritEnv: [],
    codexConfig: '',
    skill: '',
    context: '',
  };
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await mkdir(join(input.root, 'supervisor'));
  await writeFile(
    join(input.root, 'supervisor', 'owner.json'),
    JSON.stringify({ pid: process.pid, build: input.supervision.build })
  );
  await ensureSharedProcess(input);
  expect(JSON.parse(await readFile(join(input.root, 'owner.json'), 'utf8'))).toEqual({
    agentId: 'agent',
    credentialsPath: '/data/agents/agent/credentials.json',
  });
});

it('gives a controller the connection it was asked for rather than the one on disk', async () => {
  const input = await fixture();
  input.restart = false;
  input.watcher = true;
  input.config.roomConnection = { connectionId: 'written-at-first-launch' };
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await mkdir(join(input.root, 'supervisor'));
  await writeFile(
    join(input.root, 'supervisor', 'owner.json'),
    JSON.stringify({ pid: process.pid, build: input.supervision.build })
  );
  input.config = structuredClone(input.config);
  input.config.roomConnection = { connectionId: 'derived-from-the-agent' };
  expect(await ensureSharedProcess(input)).toEqual({ created: false });
  const saved = JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8'));
  expect(saved.roomConnection).toEqual({ connectionId: 'derived-from-the-agent' });
});

it('replaces a supervisor an earlier deployment left running', async () => {
  const input = await fixture();
  input.restart = false;
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await writeFile(
    input.entrypoint,
    `const fs=require('node:fs');fs.appendFileSync(process.argv[2]+'/trace','new\\n');`
  );
  await mkdir(join(input.root, 'supervisor'));
  const old = spawn(
    process.execPath,
    [
      '-e',
      `${onStop(input.root, 'process.exit(0)')};console.log('ready');setInterval(()=>{},1000);`,
      input.root,
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] }
  );
  try {
    await once(old.stdout!, 'data');
    await writeFile(
      join(input.root, 'supervisor', 'owner.json'),
      JSON.stringify({
        pid: old.pid,
        build: join(input.root, 'superseded.cjs'),
      })
    );
    const exit = once(old, 'exit');
    expect(await ensureSharedProcess(input)).toEqual({ created: false });
    await exit;
    await expect.poll(async () => readFile(join(input.root, 'trace'), 'utf8')).toBe('new\n');
  } finally {
    if (old.exitCode === null) old.kill('SIGKILL');
  }
});

it('leaves a supervisor running the deployed build alone', async () => {
  const input = await fixture();
  input.restart = false;
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await writeFile(
    input.entrypoint,
    `const fs=require('node:fs');fs.appendFileSync(process.argv[2]+'/trace','new\\n');`
  );
  await mkdir(join(input.root, 'supervisor'));
  const running = spawn(
    process.execPath,
    ['-e', `console.log('ready');setInterval(()=>{},1000);`, input.root],
    { stdio: ['ignore', 'pipe', 'pipe'] }
  );
  try {
    await once(running.stdout!, 'data');
    await writeFile(
      join(input.root, 'supervisor', 'owner.json'),
      JSON.stringify({ pid: running.pid, build: input.supervision.build })
    );
    expect(await ensureSharedProcess(input)).toEqual({ created: false });
    expect(running.exitCode).toBeNull();
    await expect(readFile(join(input.root, 'trace'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
  } finally {
    if (running.exitCode === null) running.kill('SIGKILL');
  }
});

it('stops the hosts it supervises in-process when closed, and starts no more', async () => {
  const { root, entrypoint } = await fixture();
  await writeFile(
    entrypoint,
    `require('node:fs').writeFileSync(process.argv[2] + '/pid', String(process.pid));
     process.on('message', (m) => { if (m && m.kind === 'switch-stop') process.exit(0); });
     setInterval(() => {}, 1000);`
  );
  const supervision = inProcessSupervision(entrypoint, new SessionLinks());
  await supervision.start({ root, configPath: join(root, 'config.json'), watcher: false });
  const pid = Number(
    await vi.waitFor(async () => await readFile(join(root, 'pid'), 'utf8'), { timeout: 10000 })
  );

  await supervision.close();

  expect(() => process.kill(pid, 0)).toThrow(expect.objectContaining({ code: 'ESRCH' }));
  await expect(
    supervision.start({ root, configPath: join(root, 'config.json'), watcher: false })
  ).rejects.toThrow('shutting down');
});

/** Launches that start nothing, so what is written to the root can be read. */
const inert = {
  build: 'test',
  links: null,
  start: async () => {},
  stop: async () => {},
};

it('records how a session started when the launch creates it', async () => {
  const input = await fixture();
  await ensureSharedProcess({
    ...input,
    resuming: false,
    restart: false,
    supervision: inert,
    startSource: 'user',
  });

  expect(await owedSessionStart(input.root)).toBe('user');
});

it('records a launcher that said nothing as unknown rather than not at all', async () => {
  const input = await fixture();
  await ensureSharedProcess({ ...input, resuming: false, restart: false, supervision: inert });

  expect(await owedSessionStart(input.root)).toBe('unknown');
});

it('records nothing for a session that already existed', async () => {
  const input = await fixture();
  await writeFile(join(input.root, 'config.json'), JSON.stringify(input.config));
  await ensureSharedProcess({
    ...input,
    resuming: false,
    restart: false,
    supervision: inert,
    startSource: 'room',
  });

  expect(await owedSessionStart(input.root)).toBeNull();
});

it('records nothing for a watcher, which is not a session', async () => {
  const input = await fixture();
  await ensureSharedProcess({
    ...input,
    resuming: false,
    restart: false,
    watcher: true,
    supervision: inert,
    startSource: 'room',
  });

  expect(await owedSessionStart(input.root)).toBeNull();
});

it('starts the session anyway when its start cannot be recorded', async () => {
  const input = await fixture();
  // Something in the way of the record: here, a directory where the file goes.
  await mkdir(join(input.root, 'session-start.json'));
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const started = vi.fn(async () => {});

  await ensureSharedProcess({
    ...input,
    resuming: false,
    restart: false,
    supervision: { ...inert, start: started },
    startSource: 'user',
  });

  expect(started).toHaveBeenCalledOnce();
  expect(warn).toHaveBeenCalledWith(expect.stringContaining('Could not record how session'));
  // And leaves nothing half-written behind.
  expect(
    (await readdir(input.root)).filter((name) => name.includes('session-start.json.'))
  ).toEqual([]);
  warn.mockRestore();
});

it('kills a host that will not stop for its replacement, with the session hosts under it', async () => {
  // The case that blocked an update: an old watcher waiting forever on a
  // session host that had hung up, so SIGTERM never finished and every
  // replacement gave up with "has not stopped".
  const root = await mkdtemp(join(tmpdir(), 'stop-owned-'));
  const grandchildPid = join(root, 'grandchild.pid');
  const stubborn = spawn(
    process.execPath,
    [
      '-e',
      `process.on('SIGTERM', () => {});
         const child = require('node:child_process').spawn(process.execPath,
           ['-e', 'process.on("SIGTERM", () => {}); setInterval(() => {}, 1000)'],
           { detached: true, stdio: 'ignore' });
         require('node:fs').writeFileSync(process.argv[1] + '/grandchild.pid', String(child.pid));
         setInterval(() => {}, 1000);`,
      // On its command line, which is how the stop confirms the pid is still its host.
      root,
    ],
    { detached: true, stdio: 'ignore' }
  );
  try {
    let pid = 0;
    for (let attempt = 0; attempt < 100 && !pid; attempt++) {
      pid = Number(await readFile(grandchildPid, 'utf8').catch(() => '0'));
      if (!pid) await new Promise((resolve) => setTimeout(resolve, 50));
    }
    await writeFile(join(root, 'shared-owner.lock'), JSON.stringify({ pid: stubborn.pid }));

    await detachedSupervision('bundle.mjs').stop(root);

    expect(() => process.kill(stubborn.pid!, 0)).toThrow();
    expect(() => process.kill(pid, 0)).toThrow();
  } finally {
    await cleanUp(stubborn.pid);
    await rm(root, { recursive: true, force: true });
  }
}, 60_000);

describe('skills by digest on disk', () => {
  const digest = (n: number) => String(n).repeat(64).slice(0, 64);
  // What a reader from before skill indexes takes: the same strict shape
  // without the two keys, so a config naming either is refused, as main's is.
  const olderReader = sharedConfigSchema.extend({
    execution: sharedConfigSchema.shape.execution
      .unwrap()
      .omit({ skillIndex: true, skillRefs: true })
      .optional(),
  });

  async function written(skills: 'index' | 'refs' | 'none', watcher: boolean) {
    const input = await fixture();
    input.restart = false;
    input.resuming = false;
    input.watcher = watcher;
    input.config.execution = {
      credentialsPath: '/data/agents/agent/credentials.json',
      inheritEnv: [],
      codexConfig: '',
      skill: '',
      context: '',
      ...(skills === 'index'
        ? { skillIndex: { skills: [{ name: 'runbook', digest: digest(1) }], own: [0] } }
        : {}),
      ...(skills === 'refs' ? { skillRefs: [{ name: 'runbook', digest: digest(1) }] } : {}),
    };
    await mkdir(join(input.root, 'supervisor'));
    await writeFile(
      join(input.root, 'supervisor', 'owner.json'),
      JSON.stringify({ pid: process.pid, build: input.supervision.build })
    );
    await ensureSharedProcess(input);
    return input;
  }

  it.each([
    ['an agent with skills', 'index', true],
    ['a session with skills', 'refs', false],
    ['an agent without skills', 'none', true],
  ] as const)(
    'writes %s a config.json an older reader takes, its skills beside it',
    async (_, skills, watcher) => {
      const input = await written(skills, watcher);
      const config = JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8'));
      expect(olderReader.safeParse(config).success).toBe(true);
      const back = await withSkillIndexFile(input.root, sharedConfigSchema.parse(config));
      expect(back.execution?.skillIndex).toEqual(input.config.execution?.skillIndex);
      expect(back.execution?.skillRefs).toEqual(input.config.execution?.skillRefs);
    }
  );

  it('removes a damaged index once, rather than reading it on every check', async () => {
    const input = await written('none', true);
    const read = async () =>
      withSkillIndexFile(
        input.root,
        sharedConfigSchema.parse(
          JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8'))
        )
      );
    await writeFile(join(input.root, SKILL_INDEX_FILE), '{"refs":[{"na');
    expect((await read()).execution?.skillRefs).toBeUndefined();
    await expect(stat(join(input.root, SKILL_INDEX_FILE))).rejects.toThrow();
    // A folder where it goes, which nothing could write over, goes too.
    await mkdir(join(input.root, SKILL_INDEX_FILE));
    await read();
    await expect(stat(join(input.root, SKILL_INDEX_FILE))).rejects.toThrow();
  });

  it('leaves no temp file behind when its index can’t be written', async () => {
    const input = await written('none', true);
    await mkdir(join(input.root, SKILL_INDEX_FILE, 'in-the-way'), { recursive: true });
    await expect(
      writeSkillIndexFile(input.root, { refs: [{ name: 'runbook', digest: digest(1) }] })
    ).rejects.toThrow();
    expect(
      (await readdir(input.root)).filter((name) => name.startsWith(`${SKILL_INDEX_FILE}.`))
    ).toEqual([]);
  });

  it('changes the index only with its config: a launch refused before the config commits leaves the old pair', async () => {
    const input = await written('index', true);
    const before = await readFile(join(input.root, SKILL_INDEX_FILE), 'utf8');
    const config = await readFile(join(input.root, 'config.json'), 'utf8');
    // Another identity: refused once the saved config is read, before it is replaced.
    input.config.start.input.cwd = join(input.root, 'elsewhere');
    input.config.execution!.skillIndex = {
      skills: [{ name: 'other', digest: digest(2) }],
      own: [0],
    };
    await expect(ensureSharedProcess(input)).rejects.toThrow('differs from the requested session');
    expect(await readFile(join(input.root, SKILL_INDEX_FILE), 'utf8')).toBe(before);
    expect(await readFile(join(input.root, 'config.json'), 'utf8')).toBe(config);
    expect((await readdir(input.root)).filter((name) => name.includes('.json.'))).toEqual([]);
  });

  it('heals a config written without its index: the next launch puts the pair in step', async () => {
    const input = await written('index', true);
    // The index can't be put in place after the config commits (a crash would leave the same).
    await rm(join(input.root, SKILL_INDEX_FILE));
    await mkdir(join(input.root, SKILL_INDEX_FILE, 'in-the-way'), { recursive: true });
    input.config.execution!.instructions = 'Be brief.';
    input.config.execution!.skillIndex = {
      skills: [{ name: 'runbook', digest: digest(2) }],
      own: [0],
    };
    await expect(ensureSharedProcess(input)).rejects.toThrow();
    // In the window: the new config, and no index of its own yet. A reader
    // sees the config with the skills it had (here none), never a set mixed
    // from two configs.
    const between = await withSkillIndexFile(
      input.root,
      sharedConfigSchema.parse(JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8')))
    );
    expect(between.execution?.instructions).toBe('Be brief.');
    // The next launch of the same config (the controller's next pass, as the
    // revision was never recorded applied) writes the pair.
    await rm(join(input.root, SKILL_INDEX_FILE), { recursive: true, force: true });
    await ensureSharedProcess(input);
    const after = await withSkillIndexFile(
      input.root,
      sharedConfigSchema.parse(JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8')))
    );
    expect(after.execution?.skillIndex).toEqual(input.config.execution!.skillIndex);
  });

  it('drops a stale index when the config no longer names skills by digest', async () => {
    const input = await written('index', true);
    delete input.config.execution!.skillIndex;
    input.config.execution!.skills = [{ name: 'runbook', content: '# Runbook\n' }];
    await ensureSharedProcess(input);
    await expect(stat(join(input.root, SKILL_INDEX_FILE))).rejects.toThrow();
    const back = await withSkillIndexFile(
      input.root,
      sharedConfigSchema.parse(JSON.parse(await readFile(join(input.root, 'config.json'), 'utf8')))
    );
    expect(back.execution?.skillIndex).toBeUndefined();
  });
});

describe.skipIf(process.platform === 'win32')(
  'Linux outside a box: an owner record is judged by when it was written',
  () => {
    beforeEach(() => {
      judging.on = true;
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      vi.spyOn(console, 'info').mockImplementation(() => {});
    });
    afterEach(() => {
      judging.on = false;
      vi.restoreAllMocks();
    });
    const fourDaysAgo = () => new Date(Date.now() - 4 * 24 * 3600 * 1000);

    async function withRecord(record: object, written?: Date): Promise<string> {
      const root = await mkdtemp(join(tmpdir(), 'owner-record-judged-'));
      roots.push(root);
      await mkdir(join(root, 'supervisor'), { recursive: true });
      const path = join(root, 'supervisor', 'owner.json');
      await writeFile(path, JSON.stringify(record));
      if (written) await utimes(path, written, written);
      return root;
    }

    it('reads a record an earlier process with this same id left, under another token, as no supervisor', async () => {
      // A container restart: the controller has the low id the earlier one had.
      const root = await withRecord({ pid: process.pid, token: 'left-before', build: 'b' });
      await expect(liveSupervisor(root)).resolves.toBeNull();
    });

    it('reads a record older than the process holding its id now as no supervisor', async () => {
      // The id was handed on: the parent stands in for whatever holds it now.
      const root = await withRecord({ pid: process.ppid, token: 't', build: 'b' }, fourDaysAgo());
      await expect(liveSupervisor(root)).resolves.toBeNull();
    });

    it('still reads a current record of another live process as a supervisor', async () => {
      const root = await withRecord({ pid: process.ppid, token: 't', build: 'b' });
      await expect(liveSupervisor(root)).resolves.toEqual({ build: 'b' });
    });

    it('clears a record whose id another program holds now, and stops nothing', async () => {
      const root = await withRecord({ pid: process.ppid, token: 't', build: 'b' }, fourDaysAgo());
      await expect(detachedSupervision('bundle.mjs').stop(root)).resolves.toBeUndefined();
      expect(() => process.kill(process.ppid, 0)).not.toThrow();
      await expect(readFile(join(root, 'supervisor', 'owner.json'))).rejects.toMatchObject({
        code: 'ENOENT',
      });
    });

    it('clears a current record whose process does not name this root, and stops nothing', async () => {
      const root = await withRecord({ pid: process.ppid, token: 't', build: 'b' });
      const supervision = inProcessSupervision('/nonexistent-entrypoint.mjs', new SessionLinks());
      await expect(supervision.stop(root)).resolves.toBeUndefined();
      await supervision.close();
      expect(() => process.kill(process.ppid, 0)).not.toThrow();
      await expect(readFile(join(root, 'supervisor', 'owner.json'))).rejects.toMatchObject({
        code: 'ENOENT',
      });
    });

    it('still stops a live host its current record names', async () => {
      const root = await mkdtemp(join(tmpdir(), 'owner-record-live-'));
      roots.push(root);
      await mkdir(join(root, 'supervisor'));
      const host = spawn(
        process.execPath,
        [
          '-e',
          `${onStop(root, 'process.exit(0)')};console.log('ready');setInterval(()=>{},1000);`,
          root,
        ],
        { stdio: ['ignore', 'pipe', 'pipe'] }
      );
      try {
        await once(host.stdout!, 'data');
        // Written once the host runs, as a host writes its own.
        await writeFile(
          join(root, 'supervisor', 'owner.json'),
          JSON.stringify({ pid: host.pid, token: 't', build: 'b' })
        );
        const exit = once(host, 'exit');
        await detachedSupervision('bundle.mjs').stop(root);
        await exit;
      } finally {
        if (host.exitCode === null) host.kill('SIGKILL');
      }
    });

    it('without the judge, as on macOS, still refuses to stop a live process that does not name the root', async () => {
      judging.on = false;
      const root = await withRecord({ pid: process.ppid, token: 't', build: 'b' }, fourDaysAgo());
      await expect(detachedSupervision('bundle.mjs').stop(root)).rejects.toThrow(
        'The saved PID no longer identifies this SDK host'
      );
      expect(() => process.kill(process.ppid, 0)).not.toThrow();
      await expect(liveSupervisor(root)).resolves.toEqual({ build: 'b' });
    });
  }
);
