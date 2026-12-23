import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { promisify } from 'node:util';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  ENROLL_SCRIPT,
  ENROLLED_HERE_SCRIPT,
  enrolledHereResultSchema,
  enrollResultSchema,
  nodeIsNewEnough,
  PREPARE_SCRIPT,
  PRUNE_PACKAGES_SCRIPT,
  prepareResultSchema,
  pruneResultSchema,
  SEALING_KEY_SCRIPT,
  STANDARD_STOP_SCRIPT,
  sealingKeyResultSchema,
  START_SCRIPT,
  STATUS_SCRIPT,
  statusResultSchema,
  STOP_SCRIPT,
  SUPERVISOR_SCRIPT,
  systemdUnit,
} from './host-scripts';

const execute = promisify(execFile);

/**
 * Stands in for the controller bundle: `enroll` prints what the real one
 * prints, and `run` does what `mode` in its data directory says — stay up
 * until stopped, fail once and then stay up, or exit as revoked.
 */
const FAKE_CONTROLLER = String.raw`
const fs = require('node:fs'), path = require('node:path');
const [command, ...rest] = process.argv.slice(2);
const flag = (name) => rest[rest.indexOf(name) + 1];
if (command === 'enroll') {
  if (flag('--code') === 'bad') { process.stderr.write('switch-agent-controller: The enrollment code is invalid or expired.\n'); process.exit(2); }
  process.stdout.write('Enrolled as controller ctl-1 ("' + flag('--name') + '") on ' + flag('--server') + '.\n');
  if (flag('--name') === 'second-box') process.stdout.write('Data: ' + path.join(flag('--data-dir'), 'workspace-controllers', 'ws-2') + '\n');
  else if (flag('--name') !== 'old-box') process.stdout.write('Data: ' + flag('--data-dir') + '\n');
  process.exit(0);
}
if (command === 'sealing-key') {
  let publicKey = null;
  try { publicKey = fs.readFileSync(path.join(flag('--data-dir'), 'public-key'), 'utf8').trim(); } catch (e) {}
  if (publicKey === 'old-bundle') { process.stderr.write("switch-agent-controller: Unknown command 'sealing-key'.\n"); process.exit(2); }
  process.stdout.write(JSON.stringify({ publicKey, fingerprint: publicKey && 'fp' }) + '\n');
  process.exit(0);
}
const dataDir = flag('--data-dir');
const mode = fs.readFileSync(path.join(dataDir, 'mode'), 'utf8').trim();
const runs = path.join(dataDir, 'runs');
fs.appendFileSync(runs, 'run\n');
fs.writeFileSync(path.join(dataDir, 'last-args'), rest.join(' '));
if (mode === 'revoked') process.exit(3);
if (mode === 'fail-once' && fs.readFileSync(runs, 'utf8').split('\n').filter(Boolean).length === 1) process.exit(1);
process.on('SIGTERM', () => process.exit(0));
setInterval(() => {}, 1000);
`;

let home: string;
let bundle: string;

async function run(
  script: string,
  options: unknown,
  env: Record<string, string> = {}
): Promise<unknown> {
  // Not this machine's XDG_CONFIG_HOME (a CI runner sets one): a test that wants one passes it.
  const { XDG_CONFIG_HOME: _ownConfig, ...inherited } = process.env;
  const { stdout } = await execute(process.execPath, ['-e', script, JSON.stringify(options)], {
    env: { ...inherited, HOME: home, ...env },
  });
  return JSON.parse(stdout.trim().split('\n').at(-1) ?? '');
}

/** A `systemctl` on PATH that only writes down what it was asked, so no test reaches the machine's own. */
function stubSystemctl(): { path: string; calls: () => string[] } {
  const bin = join(home, 'stub-bin');
  const log = join(home, 'systemctl.log');
  mkdirSync(bin, { recursive: true });
  writeFileSync(join(bin, 'systemctl'), `#!/bin/sh\necho "$*" >> '${log}'\n`, { mode: 0o755 });
  return {
    path: `${bin}:/usr/bin:/bin`,
    calls: () => (existsSync(log) ? readFileSync(log, 'utf8').trim().split('\n') : []),
  };
}

function dataDir(): string {
  return join(home, '.local', 'state', 'switch', 'agent-controller', 'console-server-1');
}

const startedPids: number[] = [];

function runs(): number {
  try {
    return readFileSync(join(dataDir(), 'runs'), 'utf8').trim().split('\n').length;
  } catch {
    return 0;
  }
}

beforeEach(() => {
  home = mkdtempSync(join(tmpdir(), 'host-scripts-'));
  bundle = join(home, 'fake-controller.cjs');
  writeFileSync(bundle, FAKE_CONTROLLER);
});

afterEach(async () => {
  for (const pid of startedPids.splice(0))
    try {
      process.kill(pid, 'SIGTERM');
    } catch {
      // Already gone.
    }
  await delay(100);
  rmSync(home, { recursive: true, force: true });
});

describe('looking the host over', () => {
  it('says whether this build’s bundle is there, and removes other builds’ bundles', async () => {
    const directory = join(home, '.local', 'state', 'switch', 'sdk-host');
    const hash = createHash('sha256').update('controller').digest('hex');
    const first = prepareResultSchema.parse(
      await run(PREPARE_SCRIPT, { bundleName: `agent-controller-${hash}.mjs`, hash })
    );
    expect(first).toMatchObject({ present: false, directory, home, node: process.versions.node });
    writeFileSync(join(directory, `agent-controller-${hash}.mjs`), 'controller');
    const stale = `agent-controller-${'b'.repeat(64)}.mjs`;
    writeFileSync(join(directory, stale), 'old');
    const second = prepareResultSchema.parse(
      await run(PREPARE_SCRIPT, { bundleName: `agent-controller-${hash}.mjs`, hash })
    );
    expect(second.present).toBe(true);
    expect(existsSync(join(directory, stale))).toBe(false);
  });

  it.skipIf(!existsSync(join(dirname(process.execPath), 'npm')))(
    'finds npm beside the node it runs under when npm is not on the PATH',
    async () => {
      const prepared = prepareResultSchema.parse(
        await run(
          PREPARE_SCRIPT,
          { bundleName: 'agent-controller-x.mjs', hash: 'x' },
          { PATH: '/nowhere' }
        )
      );
      expect(prepared.npm).toBe(true);
    }
  );

  it('knows which Node can run the controller', () => {
    expect(nodeIsNewEnough('22.13.0')).toBe(true);
    expect(nodeIsNewEnough('24.1.0')).toBe(true);
    expect(nodeIsNewEnough('22.12.1')).toBe(false);
    expect(nodeIsNewEnough('20.18.0')).toBe(false);
  });
});

describe('reading the key logins are sealed to', () => {
  const read = async () =>
    sealingKeyResultSchema.parse(
      await run(SEALING_KEY_SCRIPT, {
        node: process.execPath,
        bundle,
        dataDir: '~/.local/state/switch/agent-controller/console-server-1',
      })
    );

  it('answers the key the controller keeps, or null when it keeps none', async () => {
    mkdirSync(dataDir(), { recursive: true });
    expect(await read()).toEqual({ ok: true, publicKey: null });
    writeFileSync(join(dataDir(), 'public-key'), 'a2V5LW9uLXRoZS1ob3N0');
    expect(await read()).toEqual({ ok: true, publicKey: 'a2V5LW9uLXRoZS1ob3N0' });
  });

  it('says why when the controller cannot answer, as a bundle from before the command', async () => {
    mkdirSync(dataDir(), { recursive: true });
    writeFileSync(join(dataDir(), 'public-key'), 'old-bundle');
    expect(await read()).toEqual({ ok: false, reason: "Unknown command 'sealing-key'." });
  });
});

describe('enrolling', () => {
  it('reports the controller it enrolled as', async () => {
    const result = enrollResultSchema.parse(
      await run(ENROLL_SCRIPT, {
        node: process.execPath,
        bundle,
        server: 'https://switch.example.com',
        code: 'swce_good',
        name: 'build-box',
        dataDir: '~/.local/state/switch/agent-controller/console-server-1',
      })
    );
    expect(result).toEqual({
      ok: true,
      controllerId: 'ctl-1',
      dataDir: '~/.local/state/switch/agent-controller/console-server-1',
    });
  });

  it('reports the folder the controller put a second workspace in', async () => {
    const result = enrollResultSchema.parse(
      await run(ENROLL_SCRIPT, {
        node: process.execPath,
        bundle,
        server: 'https://switch.example.com',
        code: 'swce_good',
        name: 'second-box',
        dataDir: '~/.local/state/switch/agent-controller/console-server-1',
      })
    );
    expect(result).toMatchObject({ ok: true, controllerId: 'ctl-1' });
    expect(result.ok && result.dataDir).toBe(join(dataDir(), 'workspace-controllers', 'ws-2'));
  });

  it('keeps the folder named when an older controller does not say', async () => {
    const result = enrollResultSchema.parse(
      await run(ENROLL_SCRIPT, {
        node: process.execPath,
        bundle,
        server: 'https://switch.example.com',
        code: 'swce_good',
        name: 'old-box',
        dataDir: '~/x',
      })
    );
    expect(result).toEqual({ ok: true, controllerId: 'ctl-1', dataDir: '~/x' });
  });

  it('reports why, when the controller refuses', async () => {
    const result = enrollResultSchema.parse(
      await run(ENROLL_SCRIPT, {
        node: process.execPath,
        bundle,
        server: 'https://switch.example.com',
        code: 'bad',
        name: 'build-box',
        dataDir: '~/x',
      })
    );
    expect(result).toEqual({ ok: false, reason: 'The enrollment code is invalid or expired.' });
  });
});

describe('the detached supervisor', () => {
  const args = () => ({
    node: process.execPath,
    bundle,
    dataDir: '~/.local/state/switch/agent-controller/console-server-1',
    sharedHost: '~/shared-host.mjs',
    path: process.env.PATH ?? '',
  });

  async function start(mode: string): Promise<void> {
    mkdirSync(dataDir(), { recursive: true });
    writeFileSync(join(dataDir(), 'mode'), mode);
    const started = (await run(START_SCRIPT, {
      supervision: 'detached',
      unit: 'unused.service',
      unitText: '',
      supervisor: SUPERVISOR_SCRIPT,
      args: args(),
    })) as { pid: number };
    startedPids.push(started.pid);
  }

  async function status() {
    return statusResultSchema.parse(
      await run(STATUS_SCRIPT, { supervision: 'detached', unit: 'unused', dataDir: args().dataDir })
    );
  }

  async function until(check: () => Promise<boolean>, ms: number): Promise<void> {
    const deadline = Date.now() + ms;
    while (!(await check())) {
      if (Date.now() > deadline) throw new Error('timed out');
      await delay(100);
    }
  }

  function alive(pid: number): boolean {
    try {
      process.kill(pid, 0);
      return true;
    } catch {
      return false;
    }
  }

  it('keeps the controller running, and stops it and its agents on request', async () => {
    await start('up');
    await until(async () => (await status()).running, 5_000);
    const supervisor = startedPids.at(-1)!;
    // Console updates it, by replacing its bundle; it follows no release Switch names.
    await until(async () => existsSync(join(dataDir(), 'last-args')), 5_000);
    expect(readFileSync(join(dataDir(), 'last-args'), 'utf8')).toContain('--updated-by-console');
    mkdirSync(join(dataDir(), 'watchers', 'agent-1'), { recursive: true });
    writeFileSync(join(dataDir(), 'controller.db'), '');
    mkdirSync(join(dataDir(), 'secrets'), { recursive: true });
    const stopped = (await run(STOP_SCRIPT, {
      supervision: 'detached',
      unit: 'unused',
      dataDir: args().dataDir,
      turnOff: true,
      wipe: true,
    })) as { turnedOff: number };
    expect(stopped.turnedOff).toBe(1);
    expect(alive(supervisor)).toBe(false);
    expect((await status()).running).toBe(false);
    expect(
      JSON.parse(readFileSync(join(dataDir(), 'watchers', 'agent-1', 'watch.json'), 'utf8'))
    ).toEqual({ enabled: false, spawn: false });
    expect(existsSync(join(dataDir(), 'controller.db'))).toBe(false);
    expect(existsSync(join(dataDir(), 'secrets'))).toBe(false);
  });

  it('stops without wiping, and can be started again, as a restart does', async () => {
    await start('up');
    await until(async () => (await status()).running, 5_000);
    const first = startedPids.at(-1)!;
    await run(STOP_SCRIPT, {
      supervision: 'detached',
      unit: 'unused',
      dataDir: args().dataDir,
      turnOff: false,
      wipe: false,
    });
    expect(alive(first)).toBe(false);
    expect(await status()).toMatchObject({ running: false, state: 'stopped' });
    await start('up');
    await until(async () => (await status()).running, 5_000);
  });

  it('starts the controller again after an error that may pass', async () => {
    await start('fail-once');
    await until(async () => runs() === 2, 12_000);
    await until(async () => (await status()).running, 2_000);
  }, 20_000);

  it('leaves a revoked controller stopped, and says so', async () => {
    await start('revoked');
    await until(async () => (await status()).state === 'exited', 5_000);
    expect(await status()).toMatchObject({ running: false, state: 'exited', code: 3 });
    await delay(300);
    expect(runs()).toBe(1);
  });

  it('reports a supervisor that died without recording it as gone, not as running', async () => {
    const exited = await execute(process.execPath, ['-e', 'console.log(process.pid)']);
    const deadPid = Number(exited.stdout.trim());
    mkdirSync(dataDir(), { recursive: true });
    writeFileSync(
      join(dataDir(), 'console-supervisor.json'),
      JSON.stringify({ pid: deadPid, state: 'running', since: '2026-10-03T14:25:00Z' })
    );
    writeFileSync(join(dataDir(), 'console-controller.log'), 'INFO Started agent\n');
    expect(await status()).toEqual({
      running: false,
      state: 'gone',
      code: null,
      log: 'INFO Started agent',
    });
  });

  it('says it was never started when the supervisor left no record', async () => {
    expect(await status()).toMatchObject({ running: false, state: 'never-started' });
  });

  it('refuses to start a second supervisor', async () => {
    await start('up');
    await until(async () => (await status()).running, 5_000);
    await expect(start('up')).rejects.toThrow(/already running/);
  });
});

describe('the systemd unit', () => {
  it('runs the controller with the host’s PATH and restarts it only on exit code 1', () => {
    const unit = systemdUnit({
      description: 'Switch agent controller',
      node: '/usr/bin/node',
      bundle: '/home/ada/.local/state/switch/sdk-host/agent-controller-x.mjs',
      dataDir: '/home/ada/.local/state/switch/agent-controller/console-server-1',
      sharedHost: '/home/ada/.local/state/switch/sdk-host/shared-host-y.mjs',
      path: '/home/ada/.local/bin:/usr/bin',
    });
    expect(unit).toContain(
      'ExecStart="/usr/bin/node" "/home/ada/.local/state/switch/sdk-host/agent-controller-x.mjs" "run" "--data-dir" "/home/ada/.local/state/switch/agent-controller/console-server-1" "--shared-host-bundle" "/home/ada/.local/state/switch/sdk-host/shared-host-y.mjs" "--updated-by-console"'
    );
    expect(unit).toContain('Environment="PATH=/home/ada/.local/bin:/usr/bin"');
    expect(unit).toContain('Restart=on-failure');
    expect(unit).toContain('RestartPreventExitStatus=2 3 4 5 6');
  });

  it('escapes systemd specifiers and variables, and refuses a newline', () => {
    const input = {
      description: 'Switch agent controller (server 100%n)',
      node: '/usr/bin/node',
      bundle: '/home/ada/100%h/$HOME/agent-controller-x.mjs',
      dataDir: '/home/ada/state',
      sharedHost: '/home/ada/shared-host-y.mjs',
      path: '/opt/50%u/bin:/usr/bin',
    };
    const unit = systemdUnit(input);
    expect(unit).toContain('Description=Switch agent controller (server 100%%n)');
    expect(unit).toContain('"/home/ada/100%%h/$$HOME/agent-controller-x.mjs"');
    expect(unit).toContain('Environment="PATH=/opt/50%%u/bin:/usr/bin"');
    expect(() =>
      systemdUnit({ ...input, dataDir: '/home/ada/state\nExecStartPre=/bin/sh' })
    ).toThrow(/control characters/);
    expect(() => systemdUnit({ ...input, description: 'x\nExecStartPre=/bin/sh' })).toThrow(
      /control characters/
    );
  });
});

describe('a standard install on the host', () => {
  const base = () => join(home, '.local', 'state', 'switch', 'agent-controller', 'server-server-1');
  const workspace = (name: string) => join(base(), 'workspace-controllers', 'switch.example', name);
  function controllerOn(name: string, packageName: string): string {
    const releases = join(workspace(name), 'releases');
    mkdirSync(releases, { recursive: true });
    symlinkSync(join(base(), packageName), join(releases, 'current'));
    return releases;
  }

  beforeEach(() => {
    for (const name of ['package-0.33.4-dev.1', 'package-0.33.4-dev.2'])
      mkdirSync(join(base(), name), { recursive: true });
  });

  it('tidies the packages no controller there runs, and none while an update is pending', async () => {
    const releases = controllerOn('workspace-a', 'package-0.33.4-dev.2');
    writeFileSync(join(releases, 'pending-update.json'), '{}');
    expect(pruneResultSchema.parse(await run(PRUNE_PACKAGES_SCRIPT, { base: base() }))).toEqual({
      pending: true,
      removed: [],
    });
    rmSync(join(releases, 'pending-update.json'));
    expect(pruneResultSchema.parse(await run(PRUNE_PACKAGES_SCRIPT, { base: base() }))).toEqual({
      pending: false,
      removed: ['package-0.33.4-dev.1'],
    });
    expect(readdirSync(base()).sort()).toEqual(['package-0.33.4-dev.2', 'workspace-controllers']);
  });

  it('removes nothing while a controller’s current link cannot be read', async () => {
    const releases = join(workspace('workspace-a'), 'releases');
    mkdirSync(releases, { recursive: true });
    // A link to itself: reading it fails, and not because it is missing.
    symlinkSync(join(releases, 'current'), join(releases, 'current'));
    expect(pruneResultSchema.parse(await run(PRUNE_PACKAGES_SCRIPT, { base: base() }))).toEqual({
      pending: true,
      removed: [],
    });
  });

  it('removes its units and data folder, and the base with its packages once no controller is left', async () => {
    controllerOn('workspace-a', 'package-0.33.4-dev.1');
    controllerOn('workspace-b', 'package-0.33.4-dev.2');
    const units = join(home, '.config', 'systemd', 'user');
    mkdirSync(units, { recursive: true });
    for (const unit of ['switch-agent-controller-aaaa', 'switch-agent-controller-aaaa-start-guard'])
      writeFileSync(join(units, `${unit}.service`), '');
    const systemctl = stubSystemctl();
    const stop = (name: string, unit: string | null) =>
      run(
        STANDARD_STOP_SCRIPT,
        { unit, dataDir: workspace(name), base: base(), wipe: true },
        { PATH: systemctl.path }
      );

    expect(await stop('workspace-a', 'switch-agent-controller-aaaa')).toEqual({
      removedBase: false,
    });
    expect(readdirSync(units)).toEqual([]);
    // The guard first: inside its window it could start the service again.
    expect(systemctl.calls().filter((call) => call.includes('disable'))).toEqual([
      '--user disable --now switch-agent-controller-aaaa-start-guard.service',
      '--user disable --now switch-agent-controller-aaaa.service',
    ]);
    expect(existsSync(workspace('workspace-a'))).toBe(false);
    expect(existsSync(join(base(), 'package-0.33.4-dev.2'))).toBe(true);

    // The last one goes with the base. No unit is named when only a package was
    // written (a release refused, or a host that did not enroll).
    expect(await stop('workspace-b', null)).toEqual({ removedBase: true });
    expect(existsSync(base())).toBe(false);
  });
});

describe('a standard install on the host, while a controller is being installed', () => {
  const base = () => join(home, '.local', 'state', 'switch', 'agent-controller', 'server-server-1');
  const placed = () => join(base(), 'workspace-controllers', 'switch.example', 'workspace-a');

  it('tidies nothing while a controller is enrolled but has no current link yet', async () => {
    mkdirSync(join(base(), 'package-0.33.4-dev.2'), { recursive: true });
    mkdirSync(placed(), { recursive: true });
    expect(pruneResultSchema.parse(await run(PRUNE_PACKAGES_SCRIPT, { base: base() }))).toEqual({
      pending: true,
      removed: [],
    });
    expect(existsSync(join(base(), 'package-0.33.4-dev.2'))).toBe(true);
  });

  it('keeps the package a controller in the base runs from when removing an install that did not enroll', async () => {
    const packageDir = join(base(), 'package-0.33.4-dev.2');
    mkdirSync(packageDir, { recursive: true });
    mkdirSync(join(placed(), 'releases'), { recursive: true });
    symlinkSync(packageDir, join(placed(), 'releases', 'current'));
    const stopped = await run(
      STANDARD_STOP_SCRIPT,
      { unit: null, dataDir: packageDir, base: base(), wipe: true },
      { PATH: stubSystemctl().path }
    );
    expect(stopped).toEqual({ removedBase: false });
    expect(existsSync(packageDir)).toBe(true);
    expect(existsSync(placed())).toBe(true);
  });

  it('removes the units from XDG_CONFIG_HOME when the host sets it, as install-service wrote them', async () => {
    const config = join(home, 'xdg-config');
    const units = join(config, 'systemd', 'user');
    mkdirSync(units, { recursive: true });
    for (const name of [
      'switch-agent-controller-1a2b3c4d',
      'switch-agent-controller-1a2b3c4d-start-guard',
    ])
      writeFileSync(join(units, `${name}.service`), '[Unit]\n');
    mkdirSync(placed(), { recursive: true });
    await run(
      STANDARD_STOP_SCRIPT,
      { unit: 'switch-agent-controller-1a2b3c4d', dataDir: placed(), base: base(), wipe: true },
      { PATH: stubSystemctl().path, XDG_CONFIG_HOME: config }
    );
    expect(readdirSync(units)).toEqual([]);
  });
});

describe('what is enrolled in this Console’s folders already', () => {
  it('asks each workspace folder with the controller’s status, a standard one through its own release', async () => {
    const carried = join(home, 'state', 'console-s1');
    const standard = join(home, 'state', 'server-s1');
    const placed = (base: string, workspace: string) =>
      join(base, 'workspace-controllers', 'switch.example', `workspace-${workspace}`);
    for (const dir of [placed(carried, 'a'), placed(carried, 'b'), placed(standard, 'a')]) {
      mkdirSync(dir, { recursive: true });
      writeFileSync(join(dir, 'controller.db'), '');
    }
    // A stand-in `status`: which controller the folder holds, and whether it was revoked.
    const status = (who: string) =>
      `const w = process.argv[process.argv.indexOf('--workspace') + 1];
       if (w.endsWith('/b')) { console.log('Controller:     c-b (\\"x\\")'); console.log('Revoked at:     2026-12-20'); }
       else console.log('Controller:     ${who} (\\"x\\")');`;
    const bundle = join(home, 'bundle.mjs');
    writeFileSync(bundle, status('c-carried'));
    const own = join(
      placed(standard, 'a'),
      'releases',
      'current',
      'lib',
      'node_modules',
      'switch-agent-controller'
    );
    mkdirSync(own, { recursive: true });
    writeFileSync(join(own, 'cli.mjs'), status('c-standard'));
    writeFileSync(
      join(own, 'package.json'),
      JSON.stringify({ version: '0.33.4-dev.1002.ga99bd0c' })
    );

    const result = enrolledHereResultSchema.parse(
      await run(ENROLLED_HERE_SCRIPT, {
        node: process.execPath,
        bundle,
        bases: [
          { kind: 'standard', base: standard },
          { kind: 'console', base: carried },
        ],
      })
    );
    expect(result.found).toEqual([
      expect.objectContaining({
        kind: 'standard',
        controllerId: 'c-standard',
        revoked: false,
        version: '0.33.4-dev.1002.ga99bd0c',
      }),
      expect.objectContaining({
        kind: 'console',
        controllerId: 'c-carried',
        revoked: false,
        dataDir: placed(carried, 'a'),
      }),
      expect.objectContaining({ kind: 'console', controllerId: 'c-b', revoked: true }),
    ]);
  });

  it('takes a package.json it can’t read as no version, and looks on', async () => {
    const standard = join(home, 'state', 'server-s2');
    const dirs = ['a', 'b'].map((w) =>
      join(standard, 'workspace-controllers', 'switch.example', `workspace-${w}`)
    );
    for (const dir of dirs) {
      const own = join(
        dir,
        'releases',
        'current',
        'lib',
        'node_modules',
        'switch-agent-controller'
      );
      mkdirSync(own, { recursive: true });
      writeFileSync(join(dir, 'controller.db'), '');
      writeFileSync(join(own, 'cli.mjs'), `console.log('Controller:     c-x ("x")');`);
    }
    writeFileSync(
      join(
        dirs[0]!,
        'releases',
        'current',
        'lib',
        'node_modules',
        'switch-agent-controller',
        'package.json'
      ),
      '{ not json'
    );
    writeFileSync(
      join(
        dirs[1]!,
        'releases',
        'current',
        'lib',
        'node_modules',
        'switch-agent-controller',
        'package.json'
      ),
      JSON.stringify({ version: '0.33.4' })
    );
    const result = enrolledHereResultSchema.parse(
      await run(ENROLLED_HERE_SCRIPT, {
        node: process.execPath,
        bundle: join(home, 'none.mjs'),
        bases: [{ kind: 'standard', base: standard }],
      })
    );
    expect(result.found.map((one) => one.version)).toEqual([null, '0.33.4']);
  });
});
