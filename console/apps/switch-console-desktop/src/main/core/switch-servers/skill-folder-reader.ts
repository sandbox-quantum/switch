/**
 * Safe local folder reader for Console skill imports.
 * Uses `lstat` (never follows symlinks), skips dot-folders/hidden files,
 * caps walked entries, and enforces the allowlist + 512 KB cap locally before upload.
 */

import { lstat, readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import {
  isAllowedSkillFileName,
  MAX_FOLDER_UPLOAD_BYTES,
  MAX_FOLDER_WALK_ENTRIES,
  MAX_SKILL_EXTRA_FILES,
  type SkillLocallySkippedFile,
} from '@switch-console/chat-ui/model/skill-files';

export type LocalSkillFolderEntry = {
  relativePath: string;
  data: Buffer;
};

export type LocalSkillFolderReadResult = {
  folderName: string;
  entries: LocalSkillFolderEntry[];
  skippedFiles: SkillLocallySkippedFile[];
};

export async function readSkillFolderSafe(
  dirPath: string,
  maxWalkEntries: number = MAX_FOLDER_WALK_ENTRIES
): Promise<LocalSkillFolderReadResult> {
  const rootStat = await lstat(dirPath);
  if (rootStat.isSymbolicLink() || !rootStat.isDirectory()) {
    throw new Error('Selected path is not a regular folder.');
  }

  const folderName = path.basename(dirPath) || 'imported-skill';
  const entries: LocalSkillFolderEntry[] = [];
  const skippedFiles: SkillLocallySkippedFile[] = [];
  let totalBytes = 0;
  let companionCount = 0;
  let walked = 0;

  async function walk(currentDir: string, prefix: string): Promise<void> {
    const dirents = await readdir(currentDir);
    dirents.sort();
    for (const name of dirents) {
      walked += 1;
      if (walked > maxWalkEntries) {
        throw new Error(
          `That folder has too many files to scan (more than ${maxWalkEntries.toLocaleString()}).`
        );
      }
      const fullPath = path.join(currentDir, name);
      const rel = prefix ? `${prefix}/${name}` : name;
      const st = await lstat(fullPath);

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
        skippedFiles.push({ path: rel, reason: 'not a text file type skills allow' });
        continue;
      }
      if (!isMain && companionCount >= MAX_SKILL_EXTRA_FILES) {
        skippedFiles.push({
          path: rel,
          reason: `over the ${MAX_SKILL_EXTRA_FILES} companion file limit`,
        });
        continue;
      }
      if (totalBytes + st.size > MAX_FOLDER_UPLOAD_BYTES) {
        throw new Error('That folder is too big to upload (more than 512 KB of skill files).');
      }
      const data = await readFile(fullPath);
      if (totalBytes + data.length > MAX_FOLDER_UPLOAD_BYTES) {
        throw new Error('That folder is too big to upload (more than 512 KB of skill files).');
      }
      totalBytes += data.length;
      if (!isMain) {
        companionCount += 1;
      }
      entries.push({ relativePath: rel, data });
    }
  }

  await walk(dirPath, '');
  if (entries.length === 0) {
    throw new Error("There's no SKILL.md in that folder.");
  }
  return { folderName, entries, skippedFiles };
}
