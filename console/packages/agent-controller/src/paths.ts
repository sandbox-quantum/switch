import { execFile } from 'node:child_process';
import { chmod, mkdir, readFile, stat, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { promisify } from 'node:util';
import { isSafeId, safeId } from '@switch-console/agent-providers';
import { ConfigurationError } from './errors';

export const DATA_DIR_ENV = 'SWITCH_CONTROLLER_DATA_DIR';

/**
 * Where the controller keeps its state when nothing names a directory:
 * macOS `~/Library/Application Support/Switch/agent-controller`, Linux
 * `$XDG_STATE_HOME/switch/agent-controller` or
 * `~/.local/state/switch/agent-controller`.
 */
export function defaultDataDir(input: {
  platform: NodeJS.Platform;
  env: NodeJS.ProcessEnv;
  home: string;
}): string {
  if (input.platform === 'darwin')
    return join(input.home, 'Library', 'Application Support', 'Switch', 'agent-controller');
  if (input.platform === 'win32') {
    const local = input.env.LOCALAPPDATA;
    if (!local)
      throw new ConfigurationError(
        `LOCALAPPDATA is not set; pass --data-dir or set ${DATA_DIR_ENV}.`
      );
    return join(local, 'Switch', 'agent-controller');
  }
  const xdg = input.env.XDG_STATE_HOME;
  // The XDG spec ignores a relative value, so does this.
  const state = xdg && isAbsolute(xdg) ? xdg : join(input.home, '.local', 'state');
  return join(state, 'switch', 'agent-controller');
}

/** `--data-dir`, then `SWITCH_CONTROLLER_DATA_DIR`, then the OS default. */
export function resolveDataDir(flag: string | undefined): string {
  const named = flag ?? process.env[DATA_DIR_ENV];
  if (named) return resolve(named);
  return defaultDataDir({ platform: process.platform, env: process.env, home: homedir() });
}

/**
 * Creates the data directory owner-only (0700), and tightens one that already
 * exists with looser permissions: it holds the controller credential and every
 * agent's relay token. Windows has no mode bits, so there its access list is
 * replaced with one that lets in this user and the system alone, inherited by
 * everything written under it.
 */
export async function ensureDataDir(dir: string): Promise<void> {
  await mkdir(dir, { recursive: true, mode: 0o700 });
  if (process.platform === 'win32') {
    await restrictToCurrentUser(dir);
    return;
  }
  const mode = (await stat(dir)).mode & 0o777;
  if (mode !== 0o700) await chmod(dir, 0o700);
}

/**
 * Where the agent hosts this controller runs keep their sessions' state, or
 * null for the user's own folder (`~/.local/state/switch/sdk-sessions`).
 *
 * A controller named a data directory of its own (`--data-dir`, or
 * `SWITCH_CONTROLLER_DATA_DIR`) keeps them in it, so a controller run apart,
 * a second one on the machine or one under test, does not share the user's.
 * Two exceptions keep the user's folder: a controller Switch Console runs,
 * whose sessions Console reads there, and a data directory that ran agents
 * before this folder existed, whose sessions are there and would otherwise
 * not be found again.
 */
export async function controllerSessionsDir(input: {
  dataDir: string;
  named: boolean;
  runByConsole: boolean;
}): Promise<string | null> {
  if (!input.named || input.runByConsole) return null;
  const dir = join(input.dataDir, 'sdk-sessions');
  if (await isDirectory(dir)) return dir;
  if (await isDirectory(join(input.dataDir, 'watchers'))) return null;
  await mkdir(dir, { recursive: true, mode: 0o700 });
  return dir;
}

async function isDirectory(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isDirectory();
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
    throw error;
  }
}

/** The well-known SID of the operating system's own account. */
const LOCAL_SYSTEM_SID = 'S-1-5-18';

/**
 * A Windows tool by its full path: a PATH with Git for Windows on it has GNU
 * tools of the same names ahead of the system's.
 */
function system32(tool: string): string {
  return join(process.env.SystemRoot ?? 'C:\\Windows', 'System32', tool);
}

async function restrictToCurrentUser(dir: string): Promise<void> {
  const execute = promisify(execFile);
  try {
    const { stdout } = await execute(system32('whoami.exe'), ['/user', '/fo', 'csv', '/nh'], {
      timeout: 15_000,
      windowsHide: true,
    });
    const sid = stdout.trim().split(',').at(-1)?.replaceAll('"', '');
    if (!sid?.startsWith('S-1-')) throw new Error(`whoami printed no SID: ${stdout.trim()}`);
    await execute(
      system32('icacls.exe'),
      [
        dir,
        '/inheritance:r',
        '/grant:r',
        `*${sid}:(OI)(CI)F`,
        '/grant:r',
        `*${LOCAL_SYSTEM_SID}:(OI)(CI)F`,
      ],
      { timeout: 15_000, windowsHide: true }
    );
  } catch (error) {
    throw new ConfigurationError(
      `Could not make ${dir} readable by this user only, and it holds the controller's credentials: ${error instanceof Error ? error.message : String(error)}`
    );
  }
}

/**
 * The folder in a data directory holding one controller's data directory per
 * workspace (`workspaceDataDir`).
 */
export const WORKSPACE_DIRS = 'workspace-controllers';

/**
 * The file marking a data directory laid out per workspace, and its version.
 * A directory without one is laid out as before: it may hold one controller
 * itself, which stays there.
 */
export const LAYOUT_FILE = 'layout.json';
export const LAYOUT_VERSION = 2;

/**
 * The data directory under `base` for a controller on `server`:
 * `workspace-<id>`, or `controller-<id>` when the server did not say its
 * workspace. The server is part of it: a workspace's id
 * is unique only on its server, and a server copied from another (a staging
 * one restored from production) has the same ones.
 */
export function workspaceDataDir(
  base: string,
  server: string,
  key: { workspaceId: string } | { controllerId: string }
): string {
  const folder =
    'workspaceId' in key
      ? workspaceFolder(key.workspaceId)
      : `controller-${safeId(key.controllerId, 'controller id')}`;
  return join(base, WORKSPACE_DIRS, serverSegment(server), folder);
}

/** A workspace's folder name, its id labelled: `workspace-<id>`. */
function workspaceFolder(workspaceId: string): string {
  return `workspace-${safeId(workspaceId, 'workspace id')}`;
}

/** A server's address as one folder name: its host and port, `localhost-8000`. */
export function serverSegment(server: string): string {
  const { host } = new URL(server);
  const segment = host.replace(/[^A-Za-z0-9._-]+/g, '-');
  if (!isSafeId(segment))
    throw new ConfigurationError(`The server address '${server}' cannot name a folder.`);
  return segment;
}

/**
 * The layout version of the data directory `base`: 1 for one with no layout
 * file. Refuses one a newer controller wrote.
 */
export async function readLayoutVersion(base: string): Promise<number> {
  let text: string;
  try {
    text = await readFile(join(base, LAYOUT_FILE), 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return 1;
    throw error;
  }
  let version: unknown;
  try {
    version = (JSON.parse(text) as { version?: unknown }).version;
  } catch {
    version = undefined;
  }
  if (typeof version !== 'number' || !Number.isInteger(version) || version < 1)
    throw new ConfigurationError(
      `${join(base, LAYOUT_FILE)} is not a layout file this controller can read.`
    );
  if (version > LAYOUT_VERSION)
    throw new ConfigurationError(
      `${base} is laid out by a newer controller (layout ${version}). Update switch-agent-controller.`
    );
  return version;
}

/** Marks `base` as laid out per workspace. */
export async function writeLayoutVersion(base: string): Promise<void> {
  await writeFile(join(base, LAYOUT_FILE), `${JSON.stringify({ version: LAYOUT_VERSION })}\n`, {
    mode: 0o600,
  });
}

/**
 * The data folder the device id names: the directory holding the workspace
 * folders, for a controller in one of them, so a machine is the same device
 * in each workspace and enrolling one again takes over the device it was
 * there. Switch keeps devices apart per workspace.
 */
export function deviceRoot(dataDir: string): string {
  const folders = dirname(dirname(dataDir));
  return basename(folders) === WORKSPACE_DIRS ? dirname(folders) : dataDir;
}

export type DataLayout = {
  root: string;
  database: string;
  secrets: string;
  agentDir: (agentId: string) => string;
  agentCredentials: (agentId: string) => string;
  watcherRoot: (agentId: string) => string;
};

/**
 * Where agents with no directory of their own work, rather than a path inside
 * a controller's data directory: for a controller that knows its workspace,
 * `~/.switch/workspaces/<server>/workspace-<workspace id>`, so agents of the same name
 * in two workspaces don't share a folder. A controller enrolled before it
 * knew its workspace, or adopting an identity, uses
 * `~/.switch/agents/<server>`, shared by every such controller on the machine
 * that talks to the server. The two trees are apart, so an agent's name never
 * meets a workspace's folder.
 */
export function serverWorkspacesDir(server: string, workspaceId: string | null): string {
  const segment = serverSegment(server);
  return workspaceId === null
    ? join(homedir(), '.switch', 'agents', segment)
    : join(homedir(), '.switch', 'workspaces', segment, workspaceFolder(workspaceId));
}

/** An agent's working directory under `workspaces`, when its definition names none. */
export function agentWorkspace(workspaces: string, name: string): string {
  return join(workspaces, safeId(name, 'agent name'));
}

/** A directory from an agent's definition with a leading `~` read as this user's home. */
export function expandHome(directory: string): string {
  return directory === '~' ||
    directory.startsWith('~/') ||
    (process.platform === 'win32' && directory.startsWith('~\\'))
    ? join(homedir(), directory.slice(1))
    : directory;
}

/**
 * Whether an agent working in `path` would be working in the controller's
 * data directory `root`, which holds its credential, its sealing key, every
 * agent's relay token and every agent host's state, or in the default one a
 * controller of another workspace lives in. Its `workspaces` folder
 * is not: agents defined before their default folder moved to the home
 * directory were given directories there by the server, and it holds nothing
 * of the controller's. Both paths are compared as given; the caller resolves
 * links. Case is ignored on macOS and Windows, whose file systems ignore it.
 */
export function insideDataDir(dataDir: string, path: string): boolean {
  // The controllers of the machine's other workspaces keep theirs beside it.
  const root = deviceRoot(dataDir);
  const fold = (value: string) =>
    process.platform === 'darwin' || process.platform === 'win32' ? value.toLowerCase() : value;
  const target = fold(resolve(path));
  const within = (dir: string) => {
    const rest = relative(fold(resolve(dir)), target);
    return rest === '' || (rest !== '..' && !rest.startsWith(`..${sep}`) && !isAbsolute(rest));
  };
  return within(root) && !within(join(root, 'workspaces'));
}

export function dataLayout(root: string): DataLayout {
  return {
    root,
    database: join(root, 'controller.db'),
    secrets: join(root, 'secrets'),
    agentDir: (agentId) => join(root, 'agents', safeId(agentId, 'agent id')),
    agentCredentials: (agentId) =>
      join(root, 'agents', safeId(agentId, 'agent id'), 'credentials.json'),
    watcherRoot: (agentId) => join(root, 'watchers', safeId(agentId, 'agent id')),
  };
}
