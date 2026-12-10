import { createHash } from 'node:crypto';
import { readdir, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { secretNameProblem } from '../sealed-secret';
import { ensurePrivateDirectory, fileMode } from './host-permissions';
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
  await rm(dir, { recursive: true, force: true });
  await ensurePrivateDirectory(sessionSecretsBase());
  await ensurePrivateDirectory(dir);
  return dir;
}

/** Writes a secret file into `dir`, refusing one that exists or is a symlink. */
export async function writeSessionSecretFile(
  dir: string,
  name: string,
  value: string
): Promise<string> {
  const path = join(dir, secretFileName(name));
  // `wx` is O_CREAT|O_EXCL: it fails on any existing entry, a symlink included, and never follows one.
  await writeFile(path, value, { flag: 'wx', mode: fileMode(0o600) });
  return path;
}

export async function removeSessionSecretFile(dir: string, name: string): Promise<void> {
  await rm(join(dir, secretFileName(name)), { force: true });
}

export async function removeSessionSecrets(sessionId: string): Promise<void> {
  await rm(sessionSecretsDir(sessionId), { recursive: true, force: true });
}

/**
 * Removes every session's secrets directory but the live sessions', as a host
 * starts. Leaves anything that is not a session's directory, and never
 * follows a symlink out of the base.
 */
export async function sweepSessionSecrets(liveSessionIds: Iterable<string>): Promise<void> {
  const base = sessionSecretsBase();
  let entries;
  try {
    entries = await readdir(base, { withFileTypes: true });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    throw error;
  }
  const live = new Set([...liveSessionIds].map(sessionDirName));
  for (const entry of entries)
    if (entry.isDirectory() && /^[0-9a-f]{64}$/.test(entry.name) && !live.has(entry.name))
      await rm(join(base, entry.name), { recursive: true, force: true });
}

function sessionDirName(sessionId: string): string {
  return createHash('sha256').update(sessionId).digest('hex');
}

function secretFileName(name: string): string {
  const problem = secretNameProblem(name);
  if (problem) throw new Error(`The secret file name '${name}' ${problem}.`);
  return name;
}
