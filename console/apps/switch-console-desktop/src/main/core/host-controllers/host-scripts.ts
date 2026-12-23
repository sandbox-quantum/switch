import {
  IS_PROCESS_ALIVE,
  systemdEnvironment,
  systemdExecCommand,
  systemdText,
} from '@switch-console/agent-providers';
import { z } from 'zod';

/**
 * The scripts Console runs with `node -e` on an SSH host to install, run and
 * remove the headless agent controller there. They are plain CommonJS for
 * whatever Node the host has: the check that it is new enough is one of them.
 *
 * Paths starting `~/` are the host's home. Every script takes one argument,
 * the JSON of its options, and prints one line of JSON.
 */

/** The controller stores its state with `node:sqlite`, which Node has from 22.13. */
export const MIN_NODE = [22, 13] as const;

const EXPAND = String.raw`${IS_PROCESS_ALIVE}const os = require('node:os'), path = require('node:path'), fs = require('node:fs'), cp = require('node:child_process'), crypto = require('node:crypto');
const expand = (p) => p === '~' ? os.homedir() : p.startsWith('~/') ? path.join(os.homedir(), p.slice(2)) : p;
const readJson = (file) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch (e) { if (e.code === 'ENOENT') return null; throw e; } };
const put = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const tmp = file + '.' + crypto.randomUUID();
  fs.writeFileSync(tmp, text, { mode: mode || 0o600 });
  fs.renameSync(tmp, file);
};
`;

/**
 * Looks the host over before anything is installed: its Node, whether this
 * build's controller bundle is there already (removing ones no running
 * process names), and how a long-lived process can be kept running there.
 *
 * systemd counts only with lingering on: without it, a user's units stop when
 * their last session ends, which for a host Console reaches over SSH is as
 * soon as Console disconnects.
 *
 * Options: `{ bundleName, hash }`.
 */
export const PREPARE_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const directory = path.join(os.homedir(), '.local', 'state', 'switch', 'sdk-host');
fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
let present = false;
try { present = crypto.createHash('sha256').update(fs.readFileSync(path.join(directory, o.bundleName))).digest('hex') === o.hash; }
catch (e) { if (e.code !== 'ENOENT') throw e; }
let running = '';
try { running = cp.execFileSync('ps', ['-eo', 'args='], { encoding: 'utf8' }); } catch (e) {}
for (const name of fs.readdirSync(directory))
  if (name !== o.bundleName && /^agent-controller-[a-f0-9]{64}\.mjs$/.test(name) && running && !running.includes(name))
    fs.rmSync(path.join(directory, name), { force: true });
// npm where the controller's updater looks for it: beside this node, then on the PATH.
let npm = fs.existsSync(path.join(path.dirname(process.execPath), 'npm'));
if (!npm) try { cp.execFileSync('npm', ['--version'], { stdio: 'ignore', timeout: 10000 }); npm = true; } catch (e) {}
let systemd = false, linger = false;
try { cp.execFileSync('systemctl', ['--user', 'show-environment'], { stdio: 'ignore', timeout: 5000 }); systemd = true; } catch (e) {}
try { linger = /Linger=yes/.test(cp.execFileSync('loginctl', ['show-user', os.userInfo().username, '-p', 'Linger'], { encoding: 'utf8', timeout: 5000 })); } catch (e) {}
console.log(JSON.stringify({
  node: process.versions.node,
  execPath: process.execPath,
  path: process.env.PATH || '',
  hostname: os.hostname(),
  home: os.homedir(),
  directory,
  present,
  systemd: systemd && linger,
  platform: process.platform,
  npm,
}));
`;

export const prepareResultSchema = z.object({
  node: z.string(),
  execPath: z.string(),
  path: z.string(),
  hostname: z.string(),
  home: z.string(),
  directory: z.string(),
  present: z.boolean(),
  systemd: z.boolean(),
  platform: z.string(),
  npm: z.boolean(),
});

export type PrepareResult = z.infer<typeof prepareResultSchema>;

/** Whether a Node version is new enough for the controller. */
export function nodeIsNewEnough(version: string): boolean {
  const [major = 0, minor = 0] = version.split('.').map((part) => Number.parseInt(part, 10));
  return major > MIN_NODE[0] || (major === MIN_NODE[0] && minor >= MIN_NODE[1]);
}

/**
 * Enrolls the controller with a one-time code: runs its own `enroll`. The code
 * is on its command line only for the moment `enroll` runs, and is spent by it.
 * `dataDir` is where the controller was put, from its `Data:` line: a newer
 * controller keeps a second workspace's beside the first rather than in the
 * folder named. It is the folder named, as given, when that is where it went,
 * or when an older controller printed no such line.
 *
 * Options: `{ node, bundle, server, code, name, dataDir }`.
 */
export const ENROLL_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const dataDir = expand(o.dataDir);
const result = cp.spawnSync(o.node, [expand(o.bundle), 'enroll', '--server', o.server, '--code', o.code, '--name', o.name, '--data-dir', dataDir], { encoding: 'utf8' });
if (result.error) throw result.error;
if (result.status !== 0) {
  const reason = String(result.stderr || result.stdout || '').trim().split('\n').filter(Boolean).pop() || ('exit ' + result.status);
  console.log(JSON.stringify({ ok: false, reason: reason.replace(/^switch-agent-controller: /, '') }));
} else {
  const match = /Enrolled as controller (\S+)/.exec(result.stdout);
  const data = /^Data: (.+)$/m.exec(result.stdout);
  const placed = data && data[1] !== dataDir ? data[1] : o.dataDir;
  console.log(JSON.stringify({ ok: true, controllerId: match ? match[1] : null, dataDir: placed }));
}
`;

export const enrollResultSchema = z.discriminatedUnion('ok', [
  z.object({ ok: z.literal(true), controllerId: z.string().nullable(), dataDir: z.string() }),
  z.object({ ok: z.literal(false), reason: z.string() }),
]);

/**
 * The public key the controller seals provider logins to, read on the host
 * through its own `sealing-key` command, so Console seals to the machine's
 * key rather than the copy Switch relays. The command only reads; it never
 * makes a key. A bundle from before the command answers `ok: false`.
 *
 * Options: `{ node, bundle, dataDir }`.
 */
export const SEALING_KEY_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const result = cp.spawnSync(o.node, [expand(o.bundle), 'sealing-key', '--data-dir', expand(o.dataDir)], { encoding: 'utf8', timeout: 20000 });
if (result.error) throw result.error;
const last = (text) => String(text || '').trim().split('\n').filter(Boolean).pop() || '';
if (result.status !== 0) {
  console.log(JSON.stringify({ ok: false, reason: (last(result.stderr) || last(result.stdout) || ('exit ' + result.status)).replace(/^switch-agent-controller: /, '') }));
} else {
  const answer = JSON.parse(last(result.stdout));
  console.log(JSON.stringify({ ok: true, publicKey: answer.publicKey }));
}
`;

export const sealingKeyResultSchema = z.discriminatedUnion('ok', [
  z.object({ ok: z.literal(true), publicKey: z.string().min(1).nullable() }),
  z.object({ ok: z.literal(false), reason: z.string() }),
]);

/**
 * Keeps the controller running under the supervisor: started again on exit
 * code 1 with a backoff, and left stopped on 0 (stopped), 2 (configuration),
 * 3 (revoked), 4 (taken over), 5 (needs a newer controller) and 6 (credential
 * not known), as the controller's README asks of any
 * supervisor. Records itself in `console-supervisor.json` in the data
 * directory. A run that lasted ten minutes resets the backoff.
 *
 * Options: `{ node, bundle, dataDir, sharedHost, path }`.
 */
export const SUPERVISOR_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const dataDir = expand(o.dataDir);
const stateFile = path.join(dataDir, 'console-supervisor.json');
let child = null, stopping = false, attempt = 0;
const record = (extra) => put(stateFile, JSON.stringify(Object.assign({ pid: process.pid, bundle: o.bundle, dataDir: dataDir }, extra)));
process.on('SIGTERM', () => { stopping = true; if (child) child.kill('SIGTERM'); else { record({ state: 'stopped' }); process.exit(0); } });
const start = () => {
  const started = Date.now();
  record({ state: 'running', since: new Date(started).toISOString() });
  child = cp.spawn(o.node, [expand(o.bundle), 'run', '--data-dir', dataDir, '--shared-host-bundle', expand(o.sharedHost), '--updated-by-console'], {
    stdio: 'inherit',
    env: Object.assign({}, process.env, { PATH: o.path || process.env.PATH, SWITCH_CONTROLLER_LOG_LEVEL: 'info' }),
  });
  child.on('exit', (code, signal) => {
    child = null;
    if (stopping) { record({ state: 'stopped' }); process.exit(0); }
    if ([0, 2, 3, 4, 5, 6].includes(code)) { record({ state: 'exited', code: code }); process.exit(0); }
    if (Date.now() - started > 600000) attempt = 0;
    attempt += 1;
    const wait = Math.min(5000 * Math.pow(2, Math.min(attempt - 1, 4)), 60000);
    record({ state: 'restarting', code: code, signal: signal, retryAt: new Date(Date.now() + wait).toISOString() });
    setTimeout(start, wait);
  });
};
start();
`;

/**
 * Starts the controller as a long-lived process: a systemd user unit where
 * that can outlive Console's SSH session, otherwise the supervisor above,
 * detached into a session of its own so the SSH connection closing does not
 * take it down. The detached supervisor does not come back after the host
 * reboots; a systemd unit does.
 *
 * Options: `{ supervision, unit, unitText, supervisor, args }`.
 */
export const START_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const dataDir = expand(o.args.dataDir);
fs.mkdirSync(dataDir, { recursive: true, mode: 0o700 });
if (o.supervision === 'systemd') {
  const file = path.join(os.homedir(), '.config', 'systemd', 'user', o.unit);
  put(file, o.unitText, 0o644);
  cp.execFileSync('systemctl', ['--user', 'daemon-reload']);
  cp.execFileSync('systemctl', ['--user', 'enable', o.unit]);
  cp.execFileSync('systemctl', ['--user', 'restart', o.unit]);
  console.log(JSON.stringify({ pid: null }));
} else {
  const existing = readJson(path.join(dataDir, 'console-supervisor.json'));
  if (existing && existing.pid && isProcessAlive(existing.pid, 'recorded') && ['running', 'restarting'].includes(existing.state))
    throw new Error('The controller is already running on this host (pid ' + existing.pid + ').');
  const log = fs.openSync(path.join(dataDir, 'console-controller.log'), 'a', 0o600);
  const child = cp.spawn(process.execPath, ['-e', o.supervisor, JSON.stringify(o.args)], { detached: true, stdio: ['ignore', log, log] });
  child.unref();
  console.log(JSON.stringify({ pid: child.pid }));
}
`;

/**
 * Whether the controller runs, and if not, what it last said.
 *
 * The detached supervisor records its own state, so a supervisor that died
 * without recording it (the host restarted, or it was killed) leaves a file
 * that still says `running`. Its process being gone is what counts: that is
 * reported as the state `gone`, never as the stale word in the file.
 *
 * Options: `{ supervision, unit, dataDir }`.
 */
export const STATUS_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const dataDir = expand(o.dataDir);
const tail = () => {
  const file = path.join(dataDir, 'console-controller.log');
  try { const text = fs.readFileSync(file, 'utf8'); return text.trim().split('\n').slice(-5).join('\n'); }
  catch (e) { return ''; }
};
if (o.supervision === 'systemd') {
  let state = 'unknown', code = null;
  try { state = cp.execFileSync('systemctl', ['--user', 'is-active', o.unit], { encoding: 'utf8' }).trim(); }
  catch (e) { state = String(e.stdout || 'inactive').trim() || 'inactive'; }
  try { code = Number(cp.execFileSync('systemctl', ['--user', 'show', o.unit, '-p', 'ExecMainStatus', '--value'], { encoding: 'utf8' }).trim()); } catch (e) {}
  let log = '';
  try { log = cp.execFileSync('journalctl', ['--user', '-u', o.unit, '-n', '5', '--no-pager', '-o', 'cat'], { encoding: 'utf8' }).trim(); } catch (e) {}
  console.log(JSON.stringify({ running: state === 'active' || state === 'activating', state: state, code: code, log: log }));
} else {
  const saved = readJson(path.join(dataDir, 'console-supervisor.json'));
  const claimsUp = !!(saved && ['running', 'restarting'].includes(saved.state));
  const up = claimsUp && !!saved.pid && isProcessAlive(saved.pid, 'recorded');
  const state = !saved ? 'never-started' : claimsUp && !up ? 'gone' : saved.state;
  console.log(JSON.stringify({ running: up, state: state, code: saved && saved.code !== undefined ? saved.code : null, log: up ? '' : tail() }));
}
`;

/**
 * What is already enrolled in this Console's own folders for a server on the
 * host, before setting it up: its carried `console-<serverId>` and its
 * standard `server-<serverId>`. Each workspace folder there (and a base that
 * holds a controller itself, from before workspace folders) is asked with the
 * controller's own `status`: the folder's own release when it has one, this
 * Console's bundle otherwise. Nothing is changed.
 *
 * Options: `{ node, bundle, bases: [{ kind: 'console' | 'standard', base }] }`.
 * Prints `{ found: [{ kind, base, dataDir, controllerId, revoked, version, problem }] }`.
 */
export const ENROLLED_HERE_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const found = [];
const cliIn = (dir) => path.join(dir, 'releases', 'current', 'lib', 'node_modules', 'switch-agent-controller');
for (const { kind, base: given } of o.bases) {
  const base = expand(given);
  const folders = [];
  if (fs.existsSync(path.join(base, 'controller.db'))) folders.push({ dataDir: base, args: ['--data-dir', base] });
  const root = path.join(base, 'workspace-controllers');
  let servers = [];
  try { servers = fs.readdirSync(root); } catch (e) {}
  for (const server of servers) {
    let workspaces = [];
    try { workspaces = fs.readdirSync(path.join(root, server)); } catch (e) {}
    for (const workspace of workspaces)
      if (/^workspace-/.test(workspace) && fs.existsSync(path.join(root, server, workspace, 'controller.db')))
        folders.push({ dataDir: path.join(root, server, workspace), args: ['--data-dir', base, '--workspace', server + '/' + workspace.replace(/^workspace-/, '')] });
  }
  for (const folder of folders) {
    const own = kind === 'standard' ? cliIn(folder.dataDir) : null;
    const cli = own && fs.existsSync(path.join(own, 'cli.mjs')) ? path.join(own, 'cli.mjs') : expand(o.bundle);
    let version = null;
    // A version that can't be read is no version: one bad folder doesn't stop the look.
    if (own) { try { const manifest = readJson(path.join(own, 'package.json')); version = manifest && typeof manifest.version === 'string' ? manifest.version : null; } catch (e) {} }
    const result = cp.spawnSync(o.node, [cli, 'status', ...folder.args], { encoding: 'utf8', timeout: 30000 });
    const out = String(result.stdout || '');
    const id = /^Controller:\s+(\S+)/m.exec(out);
    const problem = id ? null : (String(result.stderr || out).trim().split('\n').filter(Boolean).pop() || ('exit ' + result.status));
    found.push({ kind, base: given, dataDir: folder.dataDir, controllerId: id ? id[1] : null, revoked: /^Revoked at:/m.test(out), version, problem });
  }
}
console.log(JSON.stringify({ found }));
`;

export const enrolledHereResultSchema = z.object({
  found: z.array(
    z.object({
      kind: z.enum(['console', 'standard']),
      base: z.string(),
      dataDir: z.string(),
      controllerId: z.string().nullable(),
      revoked: z.boolean(),
      version: z.string().nullable(),
      problem: z.string().nullable(),
    })
  ),
});

export const statusResultSchema = z.object({
  running: z.boolean(),
  state: z.string(),
  code: z.number().nullable(),
  log: z.string(),
});

export type HostProcessStatus = z.infer<typeof statusResultSchema>;

/**
 * Stops the controller for good and cleans up after it: the unit disabled and
 * removed, or the supervisor stopped; every agent watcher it ran turned off
 * (the controller does that itself when it hears it was revoked, but it may
 * not have); and, with `wipe`, the controller's identity, credential and the
 * agents' relay credentials removed. Watcher roots and workspaces stay.
 *
 * Options: `{ supervision, unit, dataDir, wipe }`.
 */
export const STOP_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
const dataDir = expand(o.dataDir);
if (o.supervision === 'systemd') {
  try { cp.execFileSync('systemctl', ['--user', 'disable', '--now', o.unit], { stdio: 'ignore' }); } catch (e) {}
  fs.rmSync(path.join(os.homedir(), '.config', 'systemd', 'user', o.unit), { force: true });
  try { cp.execFileSync('systemctl', ['--user', 'daemon-reload'], { stdio: 'ignore' }); } catch (e) {}
} else {
  const saved = readJson(path.join(dataDir, 'console-supervisor.json'));
  if (saved && saved.pid && isProcessAlive(saved.pid, 'recorded')) {
    let owned = true;
    // The supervisor names its data directory as it was given, which may be the ~/ form.
    try {
      const args = cp.execFileSync('ps', ['-p', String(saved.pid), '-o', 'args='], { encoding: 'utf8' });
      owned = args.includes('console-supervisor.json') && (args.includes(dataDir) || args.includes(o.dataDir));
    } catch (e) { owned = false; }
    if (owned) {
      process.kill(saved.pid, 'SIGTERM');
      let i = 0;
      for (; i < 75 && isProcessAlive(saved.pid, 'recorded'); i++) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 200);
      if (isProcessAlive(saved.pid, 'recorded')) throw new Error('The controller on this host did not stop within 15 s of being asked (pid ' + saved.pid + ').');
    }
  }
}
let turnedOff = 0;
const watchers = path.join(dataDir, 'watchers');
let names = [];
try { names = fs.readdirSync(watchers); } catch (e) { if (e.code !== 'ENOENT') throw e; }
for (const name of names) {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/.test(name)) continue;
  put(path.join(watchers, name, 'watch.json'), JSON.stringify({ enabled: false, spawn: false }));
  turnedOff += 1;
}
if (o.wipe) {
  for (const name of ['controller.db', 'controller.db-wal', 'controller.db-shm', 'console-supervisor.json'])
    fs.rmSync(path.join(dataDir, name), { force: true });
  fs.rmSync(path.join(dataDir, 'agents'), { recursive: true, force: true });
  fs.rmSync(path.join(dataDir, 'secrets'), { recursive: true, force: true });
}
console.log(JSON.stringify({ turnedOff: turnedOff }));
`;

/**
 * The systemd user unit that runs the controller, restarted only on exit code
 * 1. `--updated-by-console`: Console replaces its bundle, so it follows no
 * release Switch names and tells Switch so.
 */
export function systemdUnit(input: {
  description: string;
  node: string;
  bundle: string;
  dataDir: string;
  sharedHost: string;
  path: string;
}): string {
  return [
    '[Unit]',
    `Description=${systemdText(input.description)}`,
    'After=network-online.target',
    'Wants=network-online.target',
    '',
    '[Service]',
    `ExecStart=${systemdExecCommand([input.node, input.bundle, 'run', '--data-dir', input.dataDir, '--shared-host-bundle', input.sharedHost, '--updated-by-console'])}`,
    `Environment=${systemdEnvironment(`PATH=${input.path}`)}`,
    'Environment=SWITCH_CONTROLLER_LOG_LEVEL=info',
    'Restart=on-failure',
    'RestartSec=5',
    'RestartPreventExitStatus=2 3 4 5 6',
    '',
    '[Install]',
    'WantedBy=default.target',
    '',
  ].join('\n');
}

/** The last line of a command's output, without the controller's own prefix: why it failed. */
const REASON = String.raw`
const reasonOf = (result) => String(result.stderr || result.stdout || '').trim().split('\n').filter(Boolean).pop()?.replace(/^switch-agent-controller: /, '') || ('exit ' + result.status);
`;

/**
 * The standard install's first step: the bootstrap (this Console's own
 * controller bundle, already on the host) installs the release the server
 * names into a prefix of its own, checked against its hash and signature,
 * and prints the CLI to run from it (`install-release`).
 *
 * Options: `{ node, bootstrap, prefix, version, url, sha256 }`.
 */
export const INSTALL_RELEASE_SCRIPT = String.raw`${EXPAND}${REASON}
const o = JSON.parse(process.argv[1]);
const result = cp.spawnSync(o.node, [expand(o.bootstrap), 'install-release', '--prefix', expand(o.prefix), '--version', o.version, '--url', o.url, '--sha256', o.sha256], { encoding: 'utf8', timeout: 600000 });
if (result.error) throw result.error;
if (result.status !== 0) console.log(JSON.stringify({ ok: false, reason: reasonOf(result) }));
else console.log(JSON.stringify({ ok: true, cli: String(result.stdout).trim().split('\n').pop() }));
`;

export const installReleaseResultSchema = z.discriminatedUnion('ok', [
  z.object({ ok: z.literal(true), cli: z.string().min(1) }),
  z.object({ ok: z.literal(false), reason: z.string() }),
]);

/**
 * The standard install's last step: the release's own `install-service`,
 * which points `<data dir>/releases/current` at the release and writes and
 * starts the user unit, named for the data folder. Prints the unit's name.
 *
 * Options: `{ node, cli, dataDir }`.
 */
export const INSTALL_SERVICE_SCRIPT = String.raw`${EXPAND}${REASON}
const o = JSON.parse(process.argv[1]);
const result = cp.spawnSync(o.node, [o.cli, 'install-service', '--data-dir', expand(o.dataDir)], { encoding: 'utf8', timeout: 120000 });
if (result.error) throw result.error;
const file = /^Installed and started: (.+\.service)$/m.exec(String(result.stdout));
if (result.status !== 0 || !file) console.log(JSON.stringify({ ok: false, reason: result.status !== 0 ? reasonOf(result) : 'install-service did not say which unit it installed' }));
else console.log(JSON.stringify({ ok: true, unit: path.basename(file[1], '.service') }));
`;

export const installServiceResultSchema = z.discriminatedUnion('ok', [
  z.object({ ok: z.literal(true), unit: z.string().min(1) }),
  z.object({ ok: z.literal(false), reason: z.string() }),
]);

/**
 * Starts a standard install's unit again, by the name Console recorded.
 *
 * Options: `{ unit }`, without `.service`.
 */
export const STANDARD_RESTART_SCRIPT = String.raw`${EXPAND}
const o = JSON.parse(process.argv[1]);
try { cp.execFileSync('systemctl', ['--user', 'reset-failed', o.unit + '.service'], { stdio: 'ignore' }); } catch (e) {}
cp.execFileSync('systemctl', ['--user', 'restart', o.unit + '.service']);
console.log(JSON.stringify({ ok: true }));
`;

/**
 * What the release packages in a standard install's base folder are to every
 * controller there: the ones a controller's `current` names (`kept`), and
 * whether any could still be in use without saying so (`unsure`: an update
 * pending, whose guard may go back to one; a controller with no `current`
 * yet, being installed; or a `current` that can't be read). Defines
 * `packagesInUse(base)`.
 */
const PACKAGES_IN_USE = String.raw`
const packagesInUse = (base) => {
  const kept = new Set();
  let unsure = false;
  let servers = [];
  try { servers = fs.readdirSync(path.join(base, 'workspace-controllers')); } catch (e) { if (e.code !== 'ENOENT') throw e; }
  for (const server of servers)
    for (const name of fs.readdirSync(path.join(base, 'workspace-controllers', server))) {
      const releases = path.join(base, 'workspace-controllers', server, name, 'releases');
      // current before the marker: an update armed in between is then seen pending.
      try { kept.add(fs.realpathSync(path.join(releases, 'current'))); } catch (e) { unsure = true; }
      if (fs.existsSync(path.join(releases, 'pending-update.json'))) unsure = true;
    }
  return { kept, unsure };
};
`;

/**
 * Stops and removes a standard install, with this Console's own commands
 * rather than the release's: its start guard unit first (inside its window
 * it could start the service again), then the unit by the name Console
 * recorded, whether or not either runs. With `wipe`, its data folder goes,
 * and the base folder with its packages once no other controller is left in
 * it.
 *
 * A package folder given as `dataDir` (an install that never enrolled) is
 * kept while any controller in the base might run from it (`packagesInUse`).
 *
 * Options: `{ unit, dataDir, base, wipe }`; `unit` without `.service`, or
 * null when none was installed.
 */
export const STANDARD_STOP_SCRIPT = String.raw`${EXPAND}${PACKAGES_IN_USE}
const o = JSON.parse(process.argv[1]);
// Where install-service wrote the units, as the controller works it out.
const config = process.env.XDG_CONFIG_HOME;
const units = path.join(config && path.isAbsolute(config) ? config : path.join(os.homedir(), '.config'), 'systemd', 'user');
if (o.unit) for (const unit of [o.unit + '-start-guard.service', o.unit + '.service']) {
  try { cp.execFileSync('systemctl', ['--user', 'disable', '--now', unit], { stdio: 'ignore' }); } catch (e) {}
  fs.rmSync(path.join(units, unit), { force: true });
  try { cp.execFileSync('systemctl', ['--user', 'reset-failed', unit], { stdio: 'ignore' }); } catch (e) {}
}
try { cp.execFileSync('systemctl', ['--user', 'daemon-reload'], { stdio: 'ignore' }); } catch (e) {}
let removedBase = false;
if (o.wipe) {
  const target = expand(o.dataDir);
  // A package (an install that never enrolled) stays while any controller in
  // the base might run from it.
  let keep = false;
  if (/^package-/.test(path.basename(target)) && fs.existsSync(target)) {
    const inUse = packagesInUse(expand(o.base));
    keep = inUse.unsure || inUse.kept.has(fs.realpathSync(target));
  }
  if (!keep) fs.rmSync(target, { recursive: true, force: true });
  const base = expand(o.base);
  let left = [];
  try {
    for (const server of fs.readdirSync(path.join(base, 'workspace-controllers')))
      for (const name of fs.readdirSync(path.join(base, 'workspace-controllers', server))) left.push(name);
  } catch (e) { if (e.code !== 'ENOENT') throw e; }
  if (left.length === 0) { fs.rmSync(base, { recursive: true, force: true }); removedBase = true; }
}
console.log(JSON.stringify({ removedBase }));
`;

/**
 * Removes the release packages in a standard install's base folder that no
 * controller there runs any more: the bootstrap's install, which the
 * controller's own pruning never reaches. Nothing while any of them might
 * still be in use (`packagesInUse`): an update pending, a controller being
 * installed with no `current` yet, or a `current` that can't be read.
 *
 * Options: `{ base }`.
 */
export const PRUNE_PACKAGES_SCRIPT = String.raw`${EXPAND}${PACKAGES_IN_USE}
const o = JSON.parse(process.argv[1]);
const base = expand(o.base);
const { kept, unsure } = packagesInUse(base);
const removed = [];
if (!unsure)
  for (const name of fs.readdirSync(base))
    if (/^package-/.test(name) && !kept.has(fs.realpathSync(path.join(base, name)))) {
      fs.rmSync(path.join(base, name), { recursive: true, force: true });
      removed.push(name);
    }
console.log(JSON.stringify({ pending: unsure, removed }));
`;

export const pruneResultSchema = z.object({ pending: z.boolean(), removed: z.array(z.string()) });
