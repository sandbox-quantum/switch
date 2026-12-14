/**
 * Path confinement and picked-zip tracking for Console skill imports.
 *
 * Defence-in-depth against a buggy or compromised renderer asking the main
 * process to read arbitrary files outside the user's home directory, through
 * symlinks, or inside hidden directories (such as `.ssh`).
 */

import { lstat, realpath } from 'node:fs/promises';
import { homedir } from 'node:os';
import path from 'node:path';

const pickedSkillZipPaths = new Set<string>();
const pickedSkillFolderPaths = new Set<string>();
const MAX_PICKED_PATHS = 64;

function recordPicked(set: Set<string>, filePath: string): void {
  const normalized = path.resolve(filePath);
  if (set.size >= MAX_PICKED_PATHS) {
    const oldest = set.values().next().value;
    if (oldest !== undefined) set.delete(oldest);
  }
  set.add(normalized);
}

/** Record a `.zip` path explicitly chosen by the user in the OS file dialog. */
export function recordPickedSkillZipPath(filePath: string): void {
  recordPicked(pickedSkillZipPaths, filePath);
}

/** Return true when `filePath` was previously chosen in the OS zip picker. */
export function isPickedSkillZipPath(filePath: string): boolean {
  return pickedSkillZipPaths.has(path.resolve(filePath));
}

/** Clear recorded picked zip paths (for tests). */
export function clearPickedSkillZipPaths(): void {
  pickedSkillZipPaths.clear();
}

/** Record a folder path explicitly chosen by the user in the OS folder dialog
 * so folders under hidden paths (`~/.claude/skills/x`, `.claude/skills`),
 * `/tmp`, or other drives can be imported when explicitly chosen. */
export function recordPickedSkillFolderPath(dirPath: string): void {
  recordPicked(pickedSkillFolderPaths, dirPath);
}

/** Return true when `dirPath` was previously chosen in the OS folder picker. */
export function isPickedSkillFolderPath(dirPath: string): boolean {
  return pickedSkillFolderPaths.has(path.resolve(dirPath));
}

/** Clear recorded picked folder paths (for tests). */
export function clearPickedSkillFolderPaths(): void {
  pickedSkillFolderPaths.clear();
}

/**
 * Verify that `rawPath` is a safe user skill source:
 * - non-empty, no NUL bytes
 * - target itself is not a symlink
 * - if explicitly chosen through the OS picker (`allowPickedZip` / `allowPickedFolder`),
 *   accepts the chosen path even outside `$HOME` or under a dot-folder (e.g.
 *   `~/.claude/skills/x`, a repo's `.claude/skills`, `/tmp`, or another drive)
 * - otherwise (e.g. drag-and-drop, where Electron passes a file path without a
 *   prior OS dialog): real path must sit strictly inside `homeDir`, with no
 *   symlinked ancestor and no dot-segment (`.ssh`, `.env`, etc.)
 * - for `kind: 'zip'`, ends with `.zip` and is a regular file
 * - for `kind: 'folder'`, is a directory
 */
export async function confineUserSkillPath(
  rawPath: string,
  opts: {
    kind: 'zip' | 'folder';
    homeDir?: string;
    allowPickedZip?: boolean;
    allowPickedFolder?: boolean;
  }
): Promise<string> {
  if (!rawPath || typeof rawPath !== 'string' || rawPath.includes('\0')) {
    throw new Error('Invalid skill path.');
  }

  const resolved = path.resolve(rawPath);
  let targetStat;
  try {
    targetStat = await lstat(resolved);
  } catch {
    throw new Error(
      opts.kind === 'zip'
        ? 'That .zip archive could not be found.'
        : 'That folder could not be found.'
    );
  }
  if (targetStat.isSymbolicLink()) {
    throw new Error('Symbolic links cannot be imported as skills.');
  }
  if (opts.kind === 'zip') {
    if (!targetStat.isFile()) {
      throw new Error('Selected path is not a regular .zip file.');
    }
    if (path.extname(resolved).toLowerCase() !== '.zip') {
      throw new Error('Selected file must be a .zip archive.');
    }
  } else if (!targetStat.isDirectory()) {
    throw new Error('Selected path is not a regular folder.');
  }

  const realTarget = await realpath(resolved);
  if (opts.kind === 'zip' && path.extname(realTarget).toLowerCase() !== '.zip') {
    throw new Error('Selected file must be a .zip archive.');
  }

  if (opts.kind === 'zip' && opts.allowPickedZip && isPickedSkillZipPath(resolved)) {
    return realTarget;
  }
  if (opts.kind === 'folder' && opts.allowPickedFolder && isPickedSkillFolderPath(resolved)) {
    return realTarget;
  }

  const realHome = await realpath(path.resolve(opts.homeDir ?? homedir()));
  const homePrefix = realHome.endsWith(path.sep) ? realHome : `${realHome}${path.sep}`;
  if (!realTarget.startsWith(homePrefix) || realTarget === realHome) {
    throw new Error('Skill files must be inside your home folder.');
  }

  const relFromHome = path.relative(realHome, realTarget);
  const relSegments = relFromHome.split(path.sep).filter(Boolean);
  if (relSegments.length === 0 || relSegments.some((seg) => seg.startsWith('.'))) {
    throw new Error('Hidden folders and files (starting with ".") cannot be imported.');
  }

  // Also reject paths reached through a symlinked ancestor inside home
  // (e.g. ~/link-to-outside/skill or ~/dir/symlink-parent/skill).
  const rawHome = path.resolve(opts.homeDir ?? homedir());
  const rawHomePrefix = rawHome.endsWith(path.sep) ? rawHome : `${rawHome}${path.sep}`;
  if (resolved.startsWith(rawHomePrefix)) {
    const rawRel = path.relative(rawHome, resolved).split(path.sep).filter(Boolean);
    let cursor = rawHome;
    for (const seg of rawRel) {
      if (seg.startsWith('.')) {
        throw new Error('Hidden folders and files (starting with ".") cannot be imported.');
      }
      cursor = path.join(cursor, seg);
      const ancestorStat = await lstat(cursor);
      if (ancestorStat.isSymbolicLink()) {
        throw new Error('Folders reached through a symbolic link cannot be imported.');
      }
    }
  } else if (resolved !== realTarget) {
    throw new Error('Folders reached through a symbolic link cannot be imported.');
  }

  return realTarget;
}
