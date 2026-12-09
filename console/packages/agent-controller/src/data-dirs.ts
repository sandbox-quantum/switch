import { existsSync } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { join } from 'node:path';
import { isSafeId } from '@switch-console/agent-providers';
import { UsageError } from './errors';
import {
  DATA_DIR_ENV,
  dataLayout,
  resolveDataDir,
  WORKSPACE_DIRS,
  workspaceDataDir,
} from './paths';
import { ControllerStore, type Workspace } from './store';

export type EnrolledDir = {
  dataDir: string;
  controllerId: string;
  server: string;
  workspace: Workspace | null;
};

/** The controllers enrolled under the default directory `base`, its own first. Revoked ones are left out. */
export async function enrolledDataDirs(base: string): Promise<EnrolledDir[]> {
  const found: EnrolledDir[] = [];
  const own = enrolledIn(base);
  if (own) found.push(own);
  let entries: string[];
  try {
    entries = (await readdir(join(base, WORKSPACE_DIRS))).sort();
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return found;
    throw error;
  }
  for (const entry of entries) {
    if (!isSafeId(entry)) continue;
    const enrolled = enrolledIn(join(base, WORKSPACE_DIRS, entry));
    if (enrolled) found.push(enrolled);
  }
  return found;
}

function enrolledIn(dataDir: string): EnrolledDir | null {
  const database = dataLayout(dataDir).database;
  if (!existsSync(database)) return null;
  const store = ControllerStore.open(database);
  try {
    const identity = store.identity();
    if (!identity || store.revokedAt()) return null;
    return {
      dataDir,
      controllerId: identity.controllerId,
      server: identity.server,
      workspace: store.workspace(),
    };
  } finally {
    store.close();
  }
}

/** How one enrolled controller is named to someone choosing between several. */
export function describeEnrolled(enrolled: EnrolledDir): string {
  const workspace = enrolled.workspace
    ? `${enrolled.workspace.name} (${enrolled.workspace.id})`
    : 'workspace not recorded';
  return `${workspace}: controller ${enrolled.controllerId} on ${enrolled.server}, in ${enrolled.dataDir}`;
}

/**
 * The data directory a command acts on when none is named: the one asked for
 * with `--workspace` (its id or name), else the only controller enrolled,
 * else the default directory. With several and no `--workspace`, a usage
 * error listing them.
 */
export function chooseDataDir(
  base: string,
  found: EnrolledDir[],
  workspace: string | undefined
): string {
  if (workspace !== undefined) {
    const wanted = workspace.trim().toLowerCase();
    const matches = found.filter(
      (enrolled) =>
        enrolled.workspace !== null &&
        (enrolled.workspace.id.toLowerCase() === wanted ||
          enrolled.workspace.name.toLowerCase() === wanted)
    );
    if (matches.length === 1) return matches[0]!.dataDir;
    if (matches.length > 1)
      throw new UsageError(
        `More than one controller here is in a workspace named '${workspace}'. Name it by its id:\n${list(matches)}`
      );
    throw new UsageError(
      found.length === 0
        ? `No controller is enrolled on this machine, in '${workspace}' or any other workspace.`
        : `No controller here is in the workspace '${workspace}'. Enrolled here:\n${list(found)}`
    );
  }
  if (found.length === 0) return base;
  if (found.length === 1) return found[0]!.dataDir;
  throw new UsageError(
    `This machine is enrolled in more than one workspace. Pick one with --workspace <id or name>, or --data-dir <dir>:\n${list(found)}`
  );
}

/**
 * Where `enroll`, given no data directory, keeps the controller it was just
 * given: the folder already holding that controller (Switch took over the
 * device it was), else the folder of a controller of the same workspace,
 * which the new one replaces, else the default directory while it holds no
 * controller, else a folder of the workspace's own (of the controller's, with
 * a server that does not say its workspace).
 */
export function enrollTarget(
  base: string,
  found: EnrolledDir[],
  enrolled: { controllerId: string; workspace: Workspace | null }
): { dataDir: string; replaces: EnrolledDir | null } {
  const same = found.find((dir) => dir.controllerId === enrolled.controllerId);
  if (same) return { dataDir: same.dataDir, replaces: null };
  const workspace = enrolled.workspace;
  const sameWorkspace =
    workspace === null ? undefined : found.find((dir) => dir.workspace?.id === workspace.id);
  if (sameWorkspace) return { dataDir: sameWorkspace.dataDir, replaces: sameWorkspace };
  if (!found.some((dir) => dir.dataDir === base)) return { dataDir: base, replaces: null };
  return {
    dataDir: workspaceDataDir(base, workspace?.id ?? enrolled.controllerId),
    replaces: null,
  };
}

function list(found: EnrolledDir[]): string {
  return found.map((enrolled) => `  ${describeEnrolled(enrolled)}`).join('\n');
}

/**
 * The data directory a command other than `enroll` acts on: the one named by
 * `--data-dir` or `SWITCH_CONTROLLER_DATA_DIR`, else one chosen among the
 * controllers in the default directory (`chooseDataDir`).
 */
export async function locateDataDir(flags: {
  dataDir: string | undefined;
  workspace: string | undefined;
}): Promise<string> {
  if (namesDataDir(flags.dataDir)) {
    if (flags.workspace !== undefined)
      throw new UsageError(
        `--workspace picks among the controllers in the default data directory; it cannot be used with --data-dir or ${DATA_DIR_ENV}.`
      );
    return resolveDataDir(flags.dataDir);
  }
  const base = resolveDataDir(undefined);
  return chooseDataDir(base, await enrolledDataDirs(base), flags.workspace);
}

/** Whether a data directory is named, by `--data-dir` or `SWITCH_CONTROLLER_DATA_DIR`. */
export function namesDataDir(flag: string | undefined): boolean {
  return Boolean(flag ?? process.env[DATA_DIR_ENV]);
}
