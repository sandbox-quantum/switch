import { mkdir, mkdtemp, readFile, rm, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ownerJudgeModule from './owner-judge';
import { CHILD_STOP_GRACE_MS, superviseSharedHost } from './supervisor';

/**
 * Whether saved ids are judged as on Linux outside a box (`ownerJudge`). Off,
 * they are not, as on macOS, whatever this runs on.
 */
const judging = vi.hoisted(() => ({ on: false }));
vi.mock('./owner-judge', async (importOriginal) => {
  const actual = await importOriginal<typeof ownerJudgeModule>();
  return { ...actual, ownerJudge: () => actual.ownerJudge(judging.on ? 'linux' : 'darwin') };
});

// Each worker exit is fenced on Windows through PowerShell, which takes seconds to start.
if (process.platform === 'win32') vi.setConfig({ testTimeout: 60_000 });

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});
async function fixture() {
  const root = await mkdtemp(join(tmpdir(), 'shared-supervisor-'));
  roots.push(root);
  return root;
}

it('restarts a crashed isolated worker and exits after a clean stop', async () => {
  const root = await fixture();
  const script = `
    const fs = require('node:fs');
    const root = ${JSON.stringify(root)};
    const marker = root + '/attempts';
    if (!fs.existsSync(marker)) {
      fs.writeFileSync(marker, '1');
      fs.writeFileSync(root + '/shared-owner.lock', JSON.stringify({pid: process.pid}));
      // A crash: a signal, or on Windows an exception's NTSTATUS exit code.
      if (process.platform === 'win32') process.exit(0xc0000005);
      process.kill(process.pid, 'SIGKILL');
    }
    fs.writeFileSync(marker, '2');
  `;
  await superviseSharedHost({
    root,
    executable: process.execPath,
    args: ['-e', script],
    env: process.env,
    signal: new AbortController().signal,
    build: 'test-bundle.mjs',
    links: null,
  });
  expect(await readFile(join(root, 'attempts'), 'utf8')).toBe('2');
  await expect(readFile(join(root, 'supervisor', 'owner.json'))).rejects.toMatchObject({
    code: 'ENOENT',
  });
});

it('reports a fatal worker failure instead of restarting it repeatedly', async () => {
  const root = await fixture();
  await expect(
    superviseSharedHost({
      root,
      executable: process.execPath,
      args: ['-e', 'process.exit(1)'],
      env: process.env,
      signal: new AbortController().signal,
      build: 'test-bundle.mjs',
      links: null,
    })
  ).rejects.toThrow('exit code 1');
  expect(
    JSON.parse(await readFile(join(root, 'supervisor', 'failure.json'), 'utf8')).message
  ).toContain('worker.log');
});

it('reaps provider descendants even after a clean worker exit', async () => {
  const root = await fixture();
  const script = `
    const fs = require('node:fs');
    const child = require('node:child_process').spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
    fs.writeFileSync(${JSON.stringify(root)} + '/provider.pid', String(child.pid));
    fs.writeFileSync(${JSON.stringify(root)} + '/shared-owner.lock', JSON.stringify({ pid: process.pid, group: process.pid, token: 'test-owner' }));
    child.unref();
  `;
  await superviseSharedHost({
    root,
    executable: process.execPath,
    args: ['-e', script],
    env: process.env,
    signal: new AbortController().signal,
    build: 'test-bundle.mjs',
    links: null,
  });
  const pid = Number(await readFile(join(root, 'provider.pid'), 'utf8'));
  expect(() => process.kill(pid, 0)).toThrow();
  await expect(readFile(join(root, 'shared-owner.lock'))).rejects.toMatchObject({ code: 'ENOENT' });
});

it('preserves the worker failure reason for Console startup', async () => {
  const root = await fixture();
  await expect(
    superviseSharedHost({
      root,
      executable: process.execPath,
      args: [
        '-e',
        "require('node:fs').writeFileSync(process.argv[1]+'/supervisor/failure.json', JSON.stringify({message:'Provider executable is missing'}));process.exit(1)",
        root,
      ],
      env: process.env,
      signal: new AbortController().signal,
      build: 'test-bundle.mjs',
      links: null,
    })
  ).rejects.toThrow('exit code 1');
  expect(JSON.parse(await readFile(join(root, 'supervisor', 'failure.json'), 'utf8')).message).toBe(
    'Provider executable is missing'
  );
});

async function leaseWorker(root: string, firstExit: number): Promise<string[]> {
  const path = join(root, 'worker.cjs');
  await writeFile(
    path,
    `
    const fs = require('node:fs');
    const root = process.argv[2];
    const marker = root + '/attempts';
    const attempt = fs.existsSync(marker) ? Number(fs.readFileSync(marker, 'utf8')) + 1 : 1;
    fs.writeFileSync(marker, String(attempt));
    if (attempt > 1)
      fs.writeFileSync(
        root + '/lock-at-relaunch',
        fs.existsSync(root + '/shared-owner.lock') ? 'present' : 'missing'
      );
    fs.writeFileSync(
      root + '/shared-owner.lock',
      JSON.stringify({ pid: process.pid, group: process.pid, token: 'test-owner' })
    );
    if (attempt === 1) process.exit(${firstExit});
  `,
    { mode: 0o700 }
  );
  return [path, root];
}

it('does not relaunch a worker that exits with a fatal code', async () => {
  const root = await fixture();
  await expect(
    superviseSharedHost({
      root,
      executable: process.execPath,
      args: await leaseWorker(root, 1),
      env: process.env,
      signal: new AbortController().signal,
      build: 'test-bundle.mjs',
      links: null,
    })
  ).rejects.toThrow('exit code 1');
  expect(await readFile(join(root, 'attempts'), 'utf8')).toBe('1');
  expect(
    JSON.parse(await readFile(join(root, 'supervisor', 'failure.json'), 'utf8')).message
  ).toContain('worker.log');
});

it('kills a worker that will not stop when asked, and everything it started', async () => {
  // A watcher waiting on a session host that hung up and stayed alive never
  // exits on SIGTERM, and a replacement waiting for it used to give up.
  const root = await fixture();
  const grandchildPid = join(root, 'grandchild.pid');
  const script = `
    const fs = require('node:fs');
    process.on('SIGTERM', () => {});
    // In a group of its own, as a session host is: killing the worker's
    // group alone would leave it.
    const child = require('node:child_process').spawn(process.execPath,
      ['-e', 'process.on("SIGTERM", () => {}); setInterval(() => {}, 1000)'],
      { detached: true, stdio: 'ignore' });
    fs.writeFileSync(${JSON.stringify(grandchildPid)}, String(child.pid));
    setInterval(() => {}, 1000);
  `;
  const abort = new AbortController();
  const supervising = superviseSharedHost({
    root,
    executable: process.execPath,
    args: ['-e', script],
    env: process.env,
    signal: abort.signal,
    build: 'test-bundle.mjs',
    links: null,
  });
  let pid = 0;
  for (let attempt = 0; attempt < 100 && !pid; attempt++) {
    try {
      pid = Number(await readFile(grandchildPid, 'utf8'));
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
  }
  expect(pid).toBeGreaterThan(0);

  const started = Date.now();
  abort.abort();
  await supervising;

  expect(Date.now() - started).toBeGreaterThanOrEqual(CHILD_STOP_GRACE_MS - 500);
  // Killed, it lingers as a zombie until whoever inherited it reaps it.
  await expect
    .poll(
      () => {
        try {
          process.kill(pid, 0);
          return true;
        } catch {
          return false;
        }
      },
      { timeout: 5_000 }
    )
    .toBe(false);
}, 30_000);

describe.skipIf(process.platform === 'win32')(
  'records an earlier run left, on Linux outside a box',
  () => {
    beforeEach(() => {
      judging.on = true;
      vi.spyOn(console, 'info').mockImplementation(() => {});
    });
    afterEach(() => {
      judging.on = false;
      vi.restoreAllMocks();
    });
    const fourDaysAgo = () => new Date(Date.now() - 4 * 24 * 3600 * 1000);

    async function withRecord(name: string, record: object, written?: Date): Promise<string> {
      const root = await fixture();
      await mkdir(join(root, 'supervisor'), { recursive: true });
      const path = join(root, name);
      await writeFile(path, JSON.stringify(record));
      if (written) await utimes(path, written, written);
      return root;
    }

    /** Supervises a worker that marks `root` and exits cleanly. */
    function supervise(root: string): Promise<void> {
      return superviseSharedHost({
        root,
        executable: process.execPath,
        args: ['-e', `require('node:fs').writeFileSync(${JSON.stringify(join(root, 'ran'))}, '1')`],
        env: process.env,
        signal: new AbortController().signal,
        build: 'test-bundle.mjs',
        links: null,
      });
    }

    it('starts over a supervisor record older than the process now holding its id, leaving that process alone', async () => {
      const root = await withRecord(
        join('supervisor', 'owner.json'),
        { pid: process.ppid, token: 'left-before', build: 'b' },
        fourDaysAgo()
      );
      await supervise(root);
      expect(await readFile(join(root, 'ran'), 'utf8')).toBe('1');
      expect(() => process.kill(process.ppid, 0)).not.toThrow();
    });

    it('starts over a supervisor record naming this process under a token it never wrote', async () => {
      const root = await withRecord(join('supervisor', 'owner.json'), {
        pid: process.pid,
        token: 'an-earlier-process',
        build: 'b',
      });
      await supervise(root);
      expect(await readFile(join(root, 'ran'), 'utf8')).toBe('1');
    });

    it('still refuses while the supervisor a current record names runs', async () => {
      const root = await withRecord(join('supervisor', 'owner.json'), {
        pid: process.ppid,
        token: 'the-parent-holds-it',
        build: 'b',
      });
      await expect(supervise(root)).rejects.toThrow(
        'The shared host supervisor is already running.'
      );
    });

    it('starts a worker rather than adopt a lock older than the process now holding its id', async () => {
      const root = await withRecord(
        'shared-owner.lock',
        { pid: process.ppid, group: process.ppid, token: 'left-before' },
        fourDaysAgo()
      );
      await supervise(root);
      expect(await readFile(join(root, 'ran'), 'utf8')).toBe('1');
      expect(() => process.kill(process.ppid, 0)).not.toThrow();
    });

    it('without the judge, as on macOS, an old record naming a live process still refuses', async () => {
      judging.on = false;
      const root = await withRecord(
        join('supervisor', 'owner.json'),
        { pid: process.ppid, token: 'left-before', build: 'b' },
        fourDaysAgo()
      );
      await expect(supervise(root)).rejects.toThrow(
        'The shared host supervisor is already running.'
      );
    });
  }
);
