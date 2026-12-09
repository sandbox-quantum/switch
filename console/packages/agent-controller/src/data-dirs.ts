import { existsSync } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { join } from 'node:path';
import { isSafeId } from '@switch-console/agent-providers';
import { UsageError } from './errors';
import {
  DATA_DIR_ENV,
  dataLayout,
  readLayoutVersion,
  resolveDataDir,
  serverSegment,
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

/**
 * The controllers enrolled in the data directory `base`: the one it holds
 * itself, laid out before workspace folders, then one per workspace folder.
 * Revoked ones are left out.
 */
export async function enrolledDataDirs(base: string): Promise<EnrolledDir[]> {
  await readLayoutVersion(base);
  const found: EnrolledDir[] = [];
  const own = enrolledIn(base);
  if (own) found.push(own);
  const folders = join(base, WORKSPACE_DIRS);
  for (const server of await safeEntries(folders))
    for (const key of await safeEntries(join(folders, server))) {
      const enrolled = enrolledIn(join(folders, server, key));
      if (enrolled) found.push(enrolled);
    }
  return found;
}

/** The folders in `dir` a workspace folder could be, sorted; none when it is missing. */
async function safeEntries(dir: string): Promise<string[]> {
  try {
    return (await readdir(dir, { withFileTypes: true }))
      .filter((entry) => entry.isDirectory() && isSafeId(entry.name))
      .map((entry) => entry.name)
      .sort();
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code === 'ENOENT' || code === 'ENOTDIR') return [];
    throw error;
  }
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
 * The data directory a command acts on, among the controllers `found` in
 * `base`: the one asked for with `--workspace` (its id or name); else, when
 * `base` was named and holds a controller itself, that one, which is how a
 * service runs it; else the only controller; else `base`. With several and
 * no `--workspace`, a usage error listing them.
 */
export function chooseDataDir(
  base: string,
  found: EnrolledDir[],
  choice: { workspace: string | undefined; named: boolean }
): string {
  const workspace = choice.workspace;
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
        ? `No controller is enrolled in ${base}, in '${workspace}' or any other workspace.`
        : `No controller here is in the workspace '${workspace}'. Enrolled here:\n${list(found)}`
    );
  }
  if (choice.named && found.some((enrolled) => enrolled.dataDir === base)) return base;
  if (found.length === 0) return base;
  if (found.length === 1) return found[0]!.dataDir;
  throw new UsageError(
    `This machine is enrolled in more than one workspace. Pick one with --workspace <id or name>:\n${list(found)}`
  );
}

/**
 * Where `enroll` keeps the controller it was just given, in the data
 * directory `base`: the folder already holding that controller (Switch took
 * over the device it was), else the folder of a controller of the same
 * workspace, which the new one replaces, else a folder of the workspace's own
 * (of the controller's, with a server that does not say its workspace). A
 * controller `base` holds itself, from before workspace folders, stays there.
 */
export function enrollTarget(
  base: string,
  found: EnrolledDir[],
  enrolled: { server: string; controllerId: string; workspace: Workspace | null }
): { dataDir: string; replaces: EnrolledDir | null } {
  const onServer = found.filter(
    (dir) => serverSegment(dir.server) === serverSegment(enrolled.server)
  );
  const same = onServer.find((dir) => dir.controllerId === enrolled.controllerId);
  if (same) return { dataDir: same.dataDir, replaces: null };
  const workspace = enrolled.workspace;
  const sameWorkspace =
    workspace === null ? undefined : onServer.find((dir) => dir.workspace?.id === workspace.id);
  if (sameWorkspace) return { dataDir: sameWorkspace.dataDir, replaces: sameWorkspace };
  return {
    dataDir: workspaceDataDir(
      base,
      enrolled.server,
      workspace ? { workspaceId: workspace.id } : { controllerId: enrolled.controllerId }
    ),
    replaces: null,
  };
}

function list(found: EnrolledDir[]): string {
  return found.map((enrolled) => `  ${describeEnrolled(enrolled)}`).join('\n');
}

/**
 * The data directory a command other than `enroll` acts on: one chosen
 * (`chooseDataDir`) among the controllers in the one named by `--data-dir` or
 * `SWITCH_CONTROLLER_DATA_DIR`, or the OS default.
 */
export async function locateDataDir(flags: {
  dataDir: string | undefined;
  workspace: string | undefined;
}): Promise<string> {
  const base = resolveDataDir(flags.dataDir);
  return chooseDataDir(base, await enrolledDataDirs(base), {
    workspace: flags.workspace,
    named: namesDataDir(flags.dataDir),
  });
}

/** Whether a data directory is named, by `--data-dir` or `SWITCH_CONTROLLER_DATA_DIR`. */
export function namesDataDir(flag: string | undefined): boolean {
  return Boolean(flag ?? process.env[DATA_DIR_ENV]);
}
