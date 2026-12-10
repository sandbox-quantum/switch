import { existsSync } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { isSafeId } from '@switch-console/agent-providers';
import { shellQuoted } from './device-policy';
import { UsageError } from './errors';
import {
  dataLayout,
  defaultDataDir,
  deviceRoot,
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
  revoked: boolean;
};

/**
 * The controllers enrolled in the data directory `base`: the one it holds
 * itself, laid out before workspace folders, then one per workspace folder.
 * Revoked ones are included, so a command naming one can say it was revoked.
 */
export async function enrolledDataDirs(base: string): Promise<EnrolledDir[]> {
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
  const held = ControllerStore.peek(database);
  if (!held) return null;
  return {
    dataDir,
    controllerId: held.identity.controllerId,
    server: held.identity.server,
    workspace: held.workspace,
    revoked: held.revoked,
  };
}

/** How one enrolled controller is named to someone choosing between several. */
export function describeEnrolled(enrolled: EnrolledDir): string {
  const argument = workspaceArgument(enrolled);
  const workspace =
    enrolled.workspace && argument
      ? `--workspace ${argument} (${enrolled.workspace.name})`
      : 'workspace not recorded';
  const revoked = enrolled.revoked ? ' (revoked)' : '';
  return `${workspace}: controller ${enrolled.controllerId}${revoked} on ${enrolled.server}, in ${enrolled.dataDir}`;
}

/**
 * The `--workspace` argument naming `enrolled` beyond doubt, as printed and
 * written into a service: `<server>/<workspace id>`. Null when it knows no
 * workspace, and only its folder names it.
 */
export function workspaceArgument(enrolled: {
  server: string;
  workspace: Workspace | null;
}): string | null {
  return enrolled.workspace ? `${serverSegment(enrolled.server)}/${enrolled.workspace.id}` : null;
}

/**
 * Whether `enrolled` is the one a typed `--workspace` value names: its
 * workspace's id or name (ignoring case), optionally after `<server>/`.
 */
function matchesWorkspace(enrolled: EnrolledDir, value: string): boolean {
  if (enrolled.workspace === null) return false;
  const typed = value.trim().toLowerCase();
  const slash = typed.lastIndexOf('/');
  const server = slash === -1 ? null : typed.slice(0, slash);
  const wanted = slash === -1 ? typed : typed.slice(slash + 1);
  if (server !== null && serverSegment(enrolled.server).toLowerCase() !== server) return false;
  return (
    enrolled.workspace.id.toLowerCase() === wanted ||
    enrolled.workspace.name.toLowerCase() === wanted
  );
}

/**
 * The data directory a command acts on, among the controllers `found` in
 * `base`: with `--workspace`, the one it names (`matchesWorkspace`), a live
 * one before a revoked one; without, `base` when it holds a controller itself
 * (revoked or not, so a service written before workspace folders never runs
 * another workspace's controller), else the only live one in its workspace
 * folders, else the only revoked one, else `base` when there is none.
 * Anything else is a usage error listing them.
 */
export function chooseDataDir(
  base: string,
  found: EnrolledDir[],
  workspace: string | undefined
): string {
  if (workspace !== undefined) {
    const all = found.filter((enrolled) => matchesWorkspace(enrolled, workspace));
    const live = all.filter((enrolled) => !enrolled.revoked);
    const matches = live.length > 0 ? live : all;
    if (matches.length === 1) return matches[0]!.dataDir;
    if (matches.length > 1)
      throw new UsageError(
        `'${workspace}' names more than one controller here. Name one as <server>/<workspace id>:\n${list(matches)}`
      );
    throw new UsageError(
      found.length === 0
        ? `No controller is enrolled in ${base}, in '${workspace}' or any other workspace.`
        : `No controller here is in the workspace '${workspace}'. Enrolled here:\n${list(found)}`
    );
  }
  if (found.some((enrolled) => enrolled.dataDir === base)) return base;
  const live = found.filter((enrolled) => !enrolled.revoked);
  const candidates = live.length > 0 ? live : found;
  if (candidates.length === 0) return base;
  if (candidates.length === 1) return candidates[0]!.dataDir;
  throw new UsageError(
    `${base} holds controllers of more than one workspace. Pick one with --workspace <server>/<workspace id>:\n${list(candidates)}`
  );
}

/**
 * Where `enroll` keeps the controller it was just given, in the data
 * directory `base`: the folder already holding that controller (Switch took
 * over the device it was), else the folder of a controller of the same
 * workspace, which the new one replaces, else a folder of the workspace's own
 * (of the controller's, with a server that does not say its workspace). A
 * controller `base` holds itself, from before workspace folders, stays there,
 * and one revoked there gives its place to the new one on the same server.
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
  // A revoked controller `base` holds itself would otherwise still answer for
  // every command naming no workspace.
  const revokedRoot = onServer.find((dir) => dir.dataDir === base && dir.revoked);
  if (revokedRoot) return { dataDir: base, replaces: revokedRoot };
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
  return chooseDataDir(base, await enrolledDataDirs(base), flags.workspace);
}

/**
 * The flags naming the controller in `dataDir` in a command printed for
 * someone to run: its data directory and workspace, or its folder when it
 * knows no workspace, and nothing for one in the default data directory
 * that knows none.
 */
export function controllerFlags(dataDir: string): string {
  const enrolled = enrolledIn(dataDir);
  const argument = enrolled ? workspaceArgument(enrolled) : null;
  if (argument)
    return ` --data-dir ${shellQuoted(deviceRoot(dataDir))} --workspace ${shellQuoted(argument)}`;
  const defaultDir = defaultDataDir({
    platform: process.platform,
    env: process.env,
    home: homedir(),
  });
  return dataDir === defaultDir ? '' : ` --data-dir ${shellQuoted(dataDir)}`;
}
