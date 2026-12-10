import { createHash } from 'node:crypto';
import { chmod, lstat, mkdir, readdir, rm, writeFile } from 'node:fs/promises';
import { basename, dirname, join } from 'node:path';
import { secretNameProblem } from '../sealed-secret';
import { sharedSessionsBase } from './launch';

/**
 * The secrets a session is given as files, each session's in a private
 * directory of its own beside the session state roots and outside any
 * project folder. The directory goes when the session ends, and a host
 * sweeps those left behind when it starts.
 */
export function sessionSecretsBase(): string {
  return join(dirname(sharedSessionsBase()), 'session-secrets');
}

export function sessionSecretsDir(sessionId: string): string {
  return join(sessionSecretsBase(), sessionDirName(sessionId));
}

/** Makes the session's secrets directory afresh, removing whatever an earlier run left in it. */
export async function createSessionSecretsDir(sessionId: string): Promise<string> {
  const dir = sessionSecretsDir(sessionId);
  await ensureOwnedPrivateDirectory(sessionSecretsBase());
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
  if (dirname(dir) !== sessionSecretsBase() || !/^[0-9a-f]{64}$/.test(basename(dir)))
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
  await assertOwnedPrivateDirectory(sessionSecretsBase());
  await assertOwnedPrivateDirectory(dir);
  // `wx` is O_CREAT|O_EXCL: it fails on any existing entry, a symlink included, and never follows one.
  await writeFile(path, value, { flag: 'wx', mode: 0o600 });
  return path;
}

export async function removeSessionSecretFile(dir: string, name: string): Promise<void> {
  const path = join(dir, secretFileName(name));
  assertSessionDirectoryPath(dir);
  if (!(await baseExists())) return;
  try {
    await assertOwnedPrivateDirectory(dir);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    throw error;
  }
  await rm(path, { force: true });
}

export async function removeSessionSecrets(sessionId: string): Promise<void> {
  if (!(await baseExists())) return;
  const dir = sessionSecretsDir(sessionId);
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
 * Removes every session's secrets directory but the live sessions', as a host
 * starts. Leaves anything that is not a session's directory, and never
 * follows a symlink out of the base.
 */
export async function sweepSessionSecrets(liveSessionIds: Iterable<string>): Promise<void> {
  if (!(await baseExists())) return;
  const base = sessionSecretsBase();
  const entries = await readdir(base, { withFileTypes: true });
  const live = new Set([...liveSessionIds].map(sessionDirName));
  for (const entry of entries)
    if (entry.isDirectory() && /^[0-9a-f]{64}$/.test(entry.name) && !live.has(entry.name))
      await rm(join(base, entry.name), { recursive: true, force: true });
}

async function baseExists(): Promise<boolean> {
  try {
    await assertOwnedPrivateDirectory(sessionSecretsBase());
    return true;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
    throw error;
  }
}

function sessionDirName(sessionId: string): string {
  return createHash('sha256').update(sessionId).digest('hex');
}

function secretFileName(name: string): string {
  const problem = secretNameProblem(name);
  if (problem) throw new Error(`The secret file name '${name}' ${problem}.`);
  return name;
}
