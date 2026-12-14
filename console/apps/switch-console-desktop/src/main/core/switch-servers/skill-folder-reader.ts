/**
 * Safe local folder reader for Console skill imports.
 * Confines the root path inside the user's home folder, uses `lstat` (never
 * follows symlinks), skips dot-folders/hidden files and unreadable entries
 * without aborting the whole walk, requires a SKILL.md before upload, and
 * enforces server-configured limits locally before upload.
 */

import { lstat, readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  isAllowedSkillFileName,
  MAX_FOLDER_WALK_ENTRIES,
  type SkillLimits,
  type SkillLocallySkippedFile,
} from '@switch-console/chat-ui/model/skill-files';
import { confineUserSkillPath } from './skill-fs-picker';

export type LocalSkillFolderEntry = {
  relativePath: string;
  data: Buffer;
};

export type LocalSkillFolderReadResult = {
  folderName: string;
  entries: LocalSkillFolderEntry[];
  skippedFiles: SkillLocallySkippedFile[];
};

export type ReadSkillFolderOptions = {
  maxWalkEntries?: number;
  limits?: SkillLimits;
  /** Override home directory for path confinement (used by unit tests). */
  homeDir?: string;
};

function hasInvalidUtf8Replacement(name: string): boolean {
  return name.includes('\uFFFD') || name.includes('\0');
}

function hasRootOrWrapperSkillMd(entries: readonly LocalSkillFolderEntry[]): boolean {
  if (entries.some((e) => e.relativePath.toLowerCase() === 'skill.md')) {
    return true;
  }
  const topDirs = new Set(entries.map((e) => e.relativePath.split('/')[0]).filter(Boolean));
  if (topDirs.size === 1 && entries.every((e) => e.relativePath.includes('/'))) {
    const prefix = `${Array.from(topDirs)[0]}/`;
    return entries.some((e) => e.relativePath.slice(prefix.length).toLowerCase() === 'skill.md');
  }
  return false;
}

export async function readSkillFolderSafe(
  dirPath: string,
  options?: number | ReadSkillFolderOptions
): Promise<LocalSkillFolderReadResult> {
  const opts: ReadSkillFolderOptions =
    typeof options === 'number' ? { maxWalkEntries: options } : (options ?? {});
  const maxWalkEntries = opts.maxWalkEntries ?? MAX_FOLDER_WALK_ENTRIES;
  const limits = opts.limits ?? DEFAULT_SKILL_LIMITS;

  const confinedDir = await confineUserSkillPath(dirPath, {
    kind: 'folder',
    ...(opts.homeDir !== undefined ? { homeDir: opts.homeDir } : {}),
  });

  const folderName = path.basename(confinedDir) || 'imported-skill';
  const entries: LocalSkillFolderEntry[] = [];
  const skippedFiles: SkillLocallySkippedFile[] = [];
  let totalBytes = 0;
  let companionCount = 0;
  let walked = 0;

  async function walk(currentDir: string, prefix: string): Promise<void> {
    let dirents: string[];
    try {
      dirents = await readdir(currentDir);
    } catch {
      if (prefix) {
        skippedFiles.push({ path: `${prefix}/`, reason: 'unreadable folder' });
        return;
      }
      throw new Error('Could not read that folder. Check its permissions.');
    }
    dirents.sort();
    for (const name of dirents) {
      walked += 1;
      if (walked > maxWalkEntries) {
        throw new Error(
          `That folder has too many files to scan (more than ${maxWalkEntries.toLocaleString()}).`
        );
      }
      const rel = prefix ? `${prefix}/${name}` : name;
      if (hasInvalidUtf8Replacement(name)) {
        skippedFiles.push({ path: rel, reason: 'unreadable file name' });
        continue;
      }
      const fullPath = path.join(currentDir, name);
      let st;
      try {
        st = await lstat(fullPath);
      } catch {
        skippedFiles.push({ path: rel, reason: 'unreadable file' });
        continue;
      }

      // Never follow symlinks.
      if (st.isSymbolicLink()) {
        skippedFiles.push({ path: rel, reason: 'symlink' });
        continue;
      }
      // Skip dot-folders and hidden files locally before upload.
      if (name.startsWith('.')) {
        skippedFiles.push({
          path: st.isDirectory() ? `${rel}/` : rel,
          reason: st.isDirectory() ? 'hidden folder' : 'hidden file',
        });
        continue;
      }
      if (st.isDirectory()) {
        await walk(fullPath, rel);
        continue;
      }
      if (!st.isFile()) {
        skippedFiles.push({ path: rel, reason: 'not a regular file' });
        continue;
      }
      const isMain = rel.toLowerCase() === 'skill.md';
      if (!isMain && !isAllowedSkillFileName(name)) {
        skippedFiles.push({ path: rel, reason: 'not a text or script file type skills allow' });
        continue;
      }
      if (!isMain && companionCount >= limits.maxExtraFiles) {
        skippedFiles.push({
          path: rel,
          reason: `over the ${limits.maxExtraFiles} companion file limit`,
        });
        continue;
      }
      if (totalBytes + st.size > limits.uploadMaxBytes) {
        throw new Error(
          `That folder is too big to upload (more than ${formatSkillBytes(limits.uploadMaxBytes)}).`
        );
      }
      let data: Buffer;
      try {
        data = await readFile(fullPath);
      } catch {
        skippedFiles.push({ path: rel, reason: 'unreadable file' });
        continue;
      }
      if (totalBytes + data.length > limits.uploadMaxBytes) {
        throw new Error(
          `That folder is too big to upload (more than ${formatSkillBytes(limits.uploadMaxBytes)}).`
        );
      }
      totalBytes += data.length;
      if (!isMain) {
        companionCount += 1;
      }
      entries.push({ relativePath: rel, data });
    }
  }

  await walk(confinedDir, '');
  if (entries.length === 0 || !hasRootOrWrapperSkillMd(entries)) {
    throw new Error("There's no SKILL.md in that folder.");
  }
  return { folderName, entries, skippedFiles };
}
