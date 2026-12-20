import { createHash } from 'node:crypto';
import { chmod, lstat, mkdir, readdir, rm, writeFile } from 'node:fs/promises';
import { basename, dirname, join } from 'node:path';
import { secretNameProblem } from '../sealed-secret';
import { sharedSessionsBase } from './launch';

/**
 * The secrets a session is given as files, each session's in a private
 * directory of its own beside the session state roots and outside any
 * project folder, under a directory for the controller that delivered them:
 * two controllers run as one user share the state folder, and one's sweep
 * must not reach the other's live sessions. The directory goes when the
 * session ends, and its controller sweeps those left behind when it starts.
 */
function sessionSecretsRoot(): string {
  return join(dirname(sharedSessionsBase()), 'session-secrets');
}

/** Where the session secrets of the controller `controllerId` are kept. */
export function sessionSecretsBase(controllerId: string): string {
  return join(sessionSecretsRoot(), hashed(controllerId));
}

export function sessionSecretsDir(controllerId: string, sessionId: string): string {
  return join(sessionSecretsBase(controllerId), hashed(sessionId));
}

/** Makes the session's secrets directory afresh, removing whatever an earlier run left in it. */
export async function createSessionSecretsDir(
  controllerId: string,
  sessionId: string
): Promise<string> {
  const dir = sessionSecretsDir(controllerId, sessionId);
  await ensureOwnedPrivateDirectory(sessionSecretsRoot());
  await ensureOwnedPrivateDirectory(sessionSecretsBase(controllerId));
  await rm(dir, { recursive: true, force: true });
  await ensureOwnedPrivateDirectory(dir);
  return dir;
}

async function assertRealDirectory(path: string) {
  const info = await lstat(path);
  if (info.isSymbolicLink() || !info.isDirectory())
    throw new Error(`The secrets path '${path}' is not a real directory.`);
  return info;
}

async function ensureOwnedPrivateDirectory(path: string): Promise<void> {
  await mkdir(dirname(path), { recursive: true });
  try {
    await mkdir(path, { mode: 0o700 });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error;
  }
  const info = await assertRealDirectory(path);
  if (process.platform === 'win32') return;
  if (info.uid !== process.getuid!())
    throw new Error(`The secrets directory '${path}' is not owned by this user.`);
  if (info.mode & 0o077) await chmod(path, 0o700);
}

async function assertOwnedPrivateDirectory(path: string): Promise<void> {
  const info = await assertRealDirectory(path);
  if (process.platform === 'win32') return;
  if (info.uid !== process.getuid!())
    throw new Error(`The secrets directory '${path}' is not owned by this user.`);
  if (info.mode & 0o077)
    throw new Error(`The secrets directory '${path}' is accessible to other users.`);
}

function assertSessionDirectoryPath(dir: string): void {
  const base = dirname(dir);
  if (
    dirname(base) !== sessionSecretsRoot() ||
    !HASH.test(basename(base)) ||
    !HASH.test(basename(dir))
  )
    throw new Error(`The path '${dir}' is not a session secrets directory.`);
}

/** Writes a secret file into `dir`, refusing one that exists or is a symlink. */
export async function writeSessionSecretFile(
  dir: string,
  name: string,
  value: string
): Promise<string> {
  const path = join(dir, secretFileName(name));
  assertSessionDirectoryPath(dir);
  await assertOwnedPrivateDirectory(sessionSecretsRoot());
  await assertOwnedPrivateDirectory(dirname(dir));
  await assertOwnedPrivateDirectory(dir);
  // `wx` is O_CREAT|O_EXCL: it fails on any existing entry, a symlink included, and never follows one.
  await writeFile(path, value, { flag: 'wx', mode: 0o600 });
  return path;
}

export async function removeSessionSecretFile(dir: string, name: string): Promise<void> {
  const path = join(dir, secretFileName(name));
  assertSessionDirectoryPath(dir);
  if (!(await baseExists(dirname(dir)))) return;
  try {
    await assertOwnedPrivateDirectory(dir);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    throw error;
  }
  await rm(path, { force: true });
}

export async function removeSessionSecrets(controllerId: string, sessionId: string): Promise<void> {
  await removeSessionSecretsAt(sessionSecretsDir(controllerId, sessionId));
}

/** Removals under way, by directory. */
const removing = new Map<string, Promise<void>>();

/**
 * Removes the session secrets directory `dir` (`createSessionSecretsDir`'s),
 * if it is there. A call while one for `dir` is under way joins it: on
 * Windows a second removal of a directory being deleted fails with EPERM.
 */
export function removeSessionSecretsAt(dir: string): Promise<void> {
  let removal = removing.get(dir);
  if (!removal) {
    removal = removeNow(dir).finally(() => removing.delete(dir));
    removing.set(dir, removal);
  }
  return removal;
}

async function removeNow(dir: string): Promise<void> {
  assertSessionDirectoryPath(dir);
  if (!(await baseExists(dirname(dir)))) return;
  let info;
  try {
    info = await lstat(dir);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    throw error;
  }
  if (!info.isSymbolicLink()) await assertOwnedPrivateDirectory(dir);
  await rm(dir, { recursive: true, force: true });
}

/**
 * Removes every one of the controller's session secrets directories but the
 * live sessions', as it starts. Leaves anything that is not a session's
 * directory, another controller's included, and never follows a symlink out
 * of the base.
 */
export async function sweepSessionSecrets(
  controllerId: string,
  liveSessionIds: Iterable<string>
): Promise<void> {
  const base = sessionSecretsBase(controllerId);
  if (!(await baseExists(base))) return;
  const entries = await readdir(base, { withFileTypes: true });
  const live = new Set([...liveSessionIds].map(hashed));
  for (const entry of entries)
    if (entry.isDirectory() && HASH.test(entry.name) && !live.has(entry.name))
      await rm(join(base, entry.name), { recursive: true, force: true });
}

/** Whether a controller's base exists, refusing one (or a root) that is not a private directory of this user's. */
async function baseExists(base: string): Promise<boolean> {
  try {
    await assertOwnedPrivateDirectory(sessionSecretsRoot());
    await assertOwnedPrivateDirectory(base);
    return true;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
    throw error;
  }
}

const HASH = /^[0-9a-f]{64}$/;

function hashed(id: string): string {
  return createHash('sha256').update(id).digest('hex');
}

function secretFileName(name: string): string {
  const problem = secretNameProblem(name);
  if (problem) throw new Error(`The secret file name '${name}' ${problem}.`);
  return name;
}
