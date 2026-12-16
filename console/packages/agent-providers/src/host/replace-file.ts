import { randomUUID } from 'node:crypto';
import { chmodSync, lstatSync, readdirSync, rmSync } from 'node:fs';
import { chmod, lstat, readdir, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

/** What Windows answers while another process has the file open. */
const SHARING_VIOLATIONS = new Set(['EPERM', 'EACCES', 'EBUSY']);
const SHARING_WAIT_MS = 5_000;

/**
 * Renames `from` over `to`. On Windows a rename onto a file another process
 * has open — a reader of the same record, an antivirus scan — is refused for
 * as long as it stays open, so it is tried again for a few seconds before
 * the refusal is passed on.
 */
export async function replaceFile(from: string, to: string): Promise<void> {
  if (process.platform !== 'win32') return rename(from, to);
  const deadline = Date.now() + SHARING_WAIT_MS;
  for (let wait = 10; ; wait = Math.min(wait * 2, 200)) {
    try {
      return await rename(from, to);
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code ?? '';
      if (!SHARING_VIOLATIONS.has(code) || Date.now() > deadline) throw error;
    }
    await delay(wait);
  }
}

/**
 * Writes `path` by writing a new file beside it and renaming that over it, so
 * whatever was at `path` (a symbolic link above all) is replaced, never
 * followed. The new file is created exclusively, so a link planted at its own
 * name is refused too. For every file Switch writes into a folder an agent
 * could have changed, such as a session's `provider-home`; `path`'s folder
 * must itself be checked (`realDirectoryUnder`).
 */
export async function writeFileReplacing(
  path: string,
  content: string | Uint8Array,
  mode = 0o600
): Promise<void> {
  const temporary = `${path}.${randomUUID()}.tmp`;
  try {
    await writeFile(temporary, content, { mode, flag: 'wx' });
    await replaceFile(temporary, path);
  } finally {
    await rm(temporary, { force: true });
  }
}

/**
 * Removes `path` and everything in it, as `rm` with `recursive` and `force`
 * does. Switch writes skill files read-only, which Windows refuses to delete,
 * so there each file is made writable first; a symbolic link is removed, never
 * followed.
 */
export async function removeTree(path: string): Promise<void> {
  // Moved to a name nobody knows first, so a link swapped in while the files
  // are made writable can't be at a place this walk reaches. A link at `path`
  // itself moves as a link.
  // Where it can't be moved (Windows refuses while a file in it is open),
  // it is removed where it is. The moved name is a dot name no CLI loads as a
  // skill, and `sweepRemovals` clears one a crash left behind.
  let doomed = join(dirname(path), `${REMOVING_PREFIX}${randomUUID()}`);
  try {
    await rename(path, doomed);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    doomed = path;
  }
  if (process.platform === 'win32') await makeWritable(doomed);
  await rm(doomed, { recursive: true, force: true });
}

const REMOVING_PREFIX = '.switch-removing-';

/** Removes what an interrupted `removeTree` left in `dir`. */
export async function sweepRemovals(dir: string): Promise<void> {
  if (!(await lstat(dir).catch(() => null))?.isDirectory()) return;
  const entries = await readdir(dir).catch(() => [] as string[]);
  for (const entry of entries)
    if (entry.startsWith(REMOVING_PREFIX)) await removeTree(join(dir, entry));
}

async function makeWritable(path: string): Promise<void> {
  const found = await lstat(path).catch(() => null);
  if (!found || found.isSymbolicLink()) return;
  if (found.isDirectory()) {
    for (const entry of await readdir(path)) await makeWritable(join(path, entry));
    return;
  }
  await chmod(path, 0o666).catch(() => undefined);
}

/**
 * `removeTree` for a moment nothing can be awaited in (a termination signal's
 * handler): files made writable first on Windows, which refuses to delete
 * read-only ones, links removed and never followed.
 */
export function removeTreeSync(path: string): void {
  if (process.platform === 'win32') makeWritableSync(path);
  rmSync(path, { recursive: true, force: true });
}

function makeWritableSync(path: string): void {
  let found;
  try {
    found = lstatSync(path);
  } catch {
    return;
  }
  if (found.isSymbolicLink()) return;
  if (found.isDirectory()) {
    for (const entry of readdirSync(path)) makeWritableSync(join(path, entry));
    return;
  }
  try {
    chmodSync(path, 0o666);
  } catch {
    // Left to `rmSync` to report.
  }
}
