import { constants } from 'node:fs';
import { lstat, open, readdir, rm } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { isSafeId, SESSION_OWNER_FILE, sharedSessionRoot } from '@switch-console/agent-providers';
import { z } from 'zod';
import type { Logger } from '../log';
import type { DataLayout } from '../paths';

/**
 * What removing an agent from this machine deletes, so nothing of it is left
 * on the box: its login copies at once, then, once its agent host is proven
 * gone, its folders and its sessions' folders (a box once
 * kept 55 removed agents' folders, because removal deleted only the relay token).
 *
 * Every path is built from an id `isSafeId` accepts (no separator, no
 * `..`), under the controller's own `agents/` and `watchers/` folders or the
 * shared sessions folder, and deleted without following a link: `rm` removes a
 * symbolic link itself, never what it points at, so an agent that planted a
 * link in its folder cannot get anything outside it deleted.
 */

/**
 * The login copies under an agent host's root: Claude's Vertex AI login,
 * Codex's and Antigravity's homes (`provider-home`), and OpenCode's data
 * folder (`provider-data`), with the fingerprints written beside them.
 */
const LOGIN_FOLDERS = ['provider-home', 'provider-data'];

/** A session folder's name: the SHA-256 of its session id (`sharedSessionRoot`). */
const SESSION_FOLDER = /^[0-9a-f]{64}$/;
/**
 * More than any session's `config.json`, including one written before skills
 * moved out of it (16 skills of 256 KiB, escaped); a bigger one is not read.
 */
const SESSION_CONFIG_LIMIT_BYTES = 32 * 1024 * 1024;
/** The owner marker an agent host writes in each session folder (`SESSION_OWNER_FILE`). */
const OWNER_MARKER_LIMIT_BYTES = 4 * 1024;

/** Only what says whose a session is; the rest of the file is left unread. */
const sessionOwnerSchema = z.object({
  session: z.object({ agentId: z.string().min(1) }),
  execution: z.object({ credentialsPath: z.string().min(1) }),
});

export interface AgentRemovalDeps {
  layout: DataLayout;
  /** Where the agents' session folders are; the shared host's by default (`sessionsFolder`). */
  sessionsBase?: string;
  log: Pick<Logger, 'info' | 'warn' | 'error'>;
}

export interface RemovalResult {
  /** Paths deleted, relative to the controller's data folder or the sessions folder. */
  deleted: string[];
  /** Paths that could not be deleted (the error code only). */
  failed: { path: string; code: string }[];
}

/** The shared host's sessions folder: the parent of every `sharedSessionRoot`. */
function sessionsFolder(): string {
  return dirname(sharedSessionRoot('any'));
}

/**
 * True when `path` is a folder itself, not a link to one: what is deleted
 * under it is then where it says, even if something in the box replaced it.
 */
async function realFolder(path: string): Promise<boolean> {
  try {
    return (await lstat(path)).isDirectory();
  } catch {
    return false;
  }
}

/**
 * Deletes `path` without following a link, when its parent is a real folder;
 * a path already gone is nothing to do. `label` is what the log may show.
 */
async function remove(path: string, label: string, result: RemovalResult): Promise<void> {
  try {
    await lstat(path);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return;
    result.failed.push({ path: label, code: (error as NodeJS.ErrnoException).code ?? 'unknown' });
    return;
  }
  if (!(await realFolder(dirname(path)))) {
    result.failed.push({ path: label, code: 'parent_not_a_folder' });
    return;
  }
  try {
    await rm(path, { recursive: true, force: true });
    result.deleted.push(label);
  } catch (error) {
    result.failed.push({ path: label, code: (error as NodeJS.ErrnoException).code ?? 'unknown' });
  }
}

/**
 * Deletes the agent's login copies: its relay token and any provider login in
 * `credentials.json`, and the login files under its agent host's root. Done
 * first and whatever else fails, before its agent host has stopped. Each
 * delete is tried on its own, so one failing leaves the others done.
 */
export async function deleteLoginCopies(
  deps: AgentRemovalDeps,
  agentId: string
): Promise<RemovalResult> {
  const result: RemovalResult = { deleted: [], failed: [] };
  if (!isSafeId(agentId)) return result;
  await remove(deps.layout.agentCredentials(agentId), `agents/${agentId}/credentials.json`, result);
  for (const folder of LOGIN_FOLDERS)
    await remove(
      join(deps.layout.watcherRoot(agentId), folder),
      `watchers/${agentId}/${folder}`,
      result
    );
  return result;
}

/**
 * Deletes the copies of a login the agent's sessions made for themselves:
 * each Codex session copies \`auth.json\` into a home of its own
 * (\`<session>/provider-home/<home>/auth.json\`), which outlives the login it
 * came from. Only the agent's own sessions (\`sessionFoldersOf\`), only that
 * file, and only through real folders: an agent's link is never followed.
 */
export async function deleteSessionLoginCopies(
  deps: AgentRemovalDeps,
  agentId: string
): Promise<RemovalResult> {
  const result: RemovalResult = { deleted: [], failed: [] };
  if (!isSafeId(agentId)) return result;
  const base = deps.sessionsBase ?? sessionsFolder();
  for (const name of (await sessionFoldersOf(deps, agentId)).found) {
    const homes = join(base, name, 'provider-home');
    if (!(await realFolder(homes))) continue;
    let entries: string[];
    try {
      entries = await readdir(homes);
    } catch {
      continue;
    }
    for (const home of entries)
      if (await realFolder(join(homes, home)))
        await remove(
          join(homes, home, 'auth.json'),
          `sessions/${name}/provider-home/${home}/auth.json`,
          result
        );
  }
  return result;
}

/**
 * The agent's session folders in the shared sessions folder: those whose
 * owner marker (`owner.json`, written by the agent host), or failing that
 * whose `config.json`, names this agent and this controller's credentials
 * file for it, so a session of Switch Console's own agents, or of another
 * controller sharing the home folder, is never one of them. A folder, file or
 * link that does not fit is passed over. `unknown`: folders with no marker
 * whose configuration is too large to read, which may be this agent's.
 */
export async function sessionFoldersOf(
  deps: AgentRemovalDeps,
  agentId: string
): Promise<{ found: string[]; unknown: string[] }> {
  const base = deps.sessionsBase ?? sessionsFolder();
  const credentialsPath = deps.layout.agentCredentials(agentId);
  let names: string[];
  try {
    names = await readdir(base);
  } catch {
    return { found: [], unknown: [] };
  }
  const found: string[] = [];
  const unknown: string[] = [];
  for (const name of names) {
    if (!SESSION_FOLDER.test(name)) continue;
    const folder = join(base, name);
    try {
      if (!(await lstat(folder)).isDirectory()) continue;
      const owner = await readSessionOwner(folder);
      if (owner === 'too_large') unknown.push(name);
      else if (owner?.agentId === agentId && owner.credentialsPath === credentialsPath)
        found.push(name);
    } catch {
      // Gone meanwhile, or not readable: not this agent's to delete.
    }
  }
  return { found, unknown };
}

/** The owner marker's shape: only what says whose a session is. */
const ownerMarkerSchema = z.object({
  agentId: z.string().min(1),
  credentialsPath: z.string().min(1),
});

async function readSessionOwner(
  folder: string
): Promise<z.infer<typeof ownerMarkerSchema> | 'too_large' | null> {
  const marker = await readCapped(join(folder, SESSION_OWNER_FILE), OWNER_MARKER_LIMIT_BYTES);
  if (marker !== null && marker !== 'too_large') {
    const parsed = ownerMarkerSchema.safeParse(parseOrNull(marker));
    if (parsed.success) return parsed.data;
  }
  // No marker: a session from before them, known by its configuration.
  const config = await readCapped(join(folder, 'config.json'), SESSION_CONFIG_LIMIT_BYTES);
  if (config === null || config === 'too_large') return config;
  const parsed = sessionOwnerSchema.safeParse(parseOrNull(config));
  return parsed.success
    ? {
        agentId: parsed.data.session.agentId,
        credentialsPath: parsed.data.execution.credentialsPath,
      }
    : null;
}

/** JSON text's value, or null for text that isn't JSON (a corrupt or half-written file). */
function parseOrNull(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

/** A regular file's text, never through a link; `too_large` past `limit`, null when absent. */
async function readCapped(path: string, limit: number): Promise<string | 'too_large' | null> {
  let file;
  try {
    file = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
  try {
    const info = await file.stat();
    if (!info.isFile()) return null;
    if (info.size > limit) return 'too_large';
    return await file.readFile('utf8');
  } finally {
    await file.close();
  }
}

/**
 * Deletes everything else of an agent whose agent host is gone: its folder in
 * `agents/`, its agent host's root in `watchers/`, and its session folders.
 * The caller proves the host stopped first; the agent's workspace (its working
 * directory, which may be a folder its owner uses) is never touched.
 */
export async function deleteAgentFolders(
  deps: AgentRemovalDeps,
  agentId: string
): Promise<RemovalResult> {
  const result: RemovalResult = { deleted: [], failed: [] };
  if (!isSafeId(agentId)) return result;
  const base = deps.sessionsBase ?? sessionsFolder();
  // Sessions first: their configs are how they are known to be this agent's,
  // and they name the credentials path, which goes with `agents/<id>`.
  const sessions = await sessionFoldersOf(deps, agentId);
  for (const name of sessions.found) await remove(join(base, name), `sessions/${name}`, result);
  if (sessions.unknown.length > 0) {
    // Folders that may be this agent's but can't be told: its `agents/` and
    // `watchers/` folders stay, so it stays a leftover, looked at again.
    for (const name of sessions.unknown)
      result.failed.push({ path: `sessions/${name}`, code: 'owner_unknown' });
    return result;
  }
  await remove(deps.layout.agentDir(agentId), `agents/${agentId}`, result);
  await remove(deps.layout.watcherRoot(agentId), `watchers/${agentId}`, result);
  return result;
}

/**
 * Agents with a folder in `agents/` or `watchers/` that `keep` does not name:
 * removed while this controller was not running, or before removal deleted
 * their folders. Only names `isSafeId` accepts, and only real folders,
 * never a link.
 */
export async function leftoverAgents(
  layout: DataLayout,
  keep: ReadonlySet<string>
): Promise<string[]> {
  const found = new Set<string>();
  for (const parent of ['agents', 'watchers']) {
    let names: string[];
    try {
      names = await readdir(join(layout.root, parent));
    } catch {
      continue;
    }
    for (const name of names) {
      if (keep.has(name) || !isSafeId(name)) continue;
      try {
        if ((await lstat(join(layout.root, parent, name))).isDirectory()) found.add(name);
      } catch {
        // Gone meanwhile.
      }
    }
  }
  return [...found].sort();
}

/** How long an agent must stay missing from successful assignments before its leftovers are deleted. */
export const LEFTOVER_MIN_MISSING_MS = 10 * 60 * 1000;

/**
 * Decides when leftovers may be deleted, so a wrong assignment cannot destroy
 * an agent's history: never on an assignment that lists no agent, never after
 * a failed fetch, and only for an agent missing from two successful
 * assignments in a row at least `minMissingMs` apart. A failed fetch, or an
 * agent seen again, starts its count again. Kept in memory, so a controller
 * restart starts every count again too.
 */
export class LeftoverWatch {
  private readonly missingSince = new Map<string, number>();

  constructor(private readonly minMissingMs: number = LEFTOVER_MIN_MISSING_MS) {}

  /** Fetching the assignment failed: nothing counted so far is trusted. */
  fetchFailed(): void {
    this.missingSince.clear();
  }

  /**
   * After a successful fetch of an assignment listing `assigned` agents at
   * `nowMs`: which of `candidates` (folders no assigned or known agent owns)
   * may be deleted now.
   */
  due(candidates: readonly string[], assigned: number, nowMs: number): string[] {
    if (assigned === 0) {
      this.missingSince.clear();
      return [];
    }
    const current = new Set(candidates);
    for (const agentId of [...this.missingSince.keys()])
      if (!current.has(agentId)) this.missingSince.delete(agentId);
    const due: string[] = [];
    for (const agentId of candidates) {
      const since = this.missingSince.get(agentId);
      if (since === undefined) this.missingSince.set(agentId, nowMs);
      else if (nowMs - since >= this.minMissingMs) due.push(agentId);
    }
    return due;
  }
}

/** One log line for a removal: ids and counts, and the folder names that failed, never a full path. */
export function logRemoval(
  log: AgentRemovalDeps['log'],
  agentId: string,
  step: 'login copies' | 'folders',
  result: RemovalResult
): void {
  if (result.failed.length > 0)
    log.error(`Could not delete all of a removed agent’s ${step}`, {
      agentId,
      deleted: result.deleted.length,
      failed: result.failed,
    });
  else if (result.deleted.length > 0)
    log.info(`Deleted a removed agent’s ${step}`, { agentId, deleted: result.deleted.length });
}
