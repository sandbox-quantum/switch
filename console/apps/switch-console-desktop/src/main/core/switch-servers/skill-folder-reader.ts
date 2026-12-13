/**
 * Safe local folder reader for Console skill imports.
 * Uses `lstat` (never follows symlinks), skips dot-folders/hidden files,
 * and enforces the allowlist + 512 KB cap locally before upload.
 */

import { lstat, readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import {
  isAllowedSkillFileName,
  MAX_FOLDER_UPLOAD_BYTES,
  MAX_SKILL_EXTRA_FILES,
} from '@shared/core/skills/file-validation';

export type LocalSkillFolderEntry = {
  relativePath: string;
  data: Buffer;
};

export type LocalSkillFolderReadResult = {
  folderName: string;
  entries: LocalSkillFolderEntry[];
  totalBytes: number;
  skippedCount: number;
};

export async function readSkillFolderSafe(dirPath: string): Promise<LocalSkillFolderReadResult> {
  const rootStat = await lstat(dirPath);
  if (rootStat.isSymbolicLink() || !rootStat.isDirectory()) {
    throw new Error('Selected path is not a regular folder.');
  }

  const folderName = path.basename(dirPath) || 'imported-skill';
  const entries: LocalSkillFolderEntry[] = [];
  let totalBytes = 0;
  let skippedCount = 0;
  let companionCount = 0;

  async function walk(currentDir: string, prefix: string): Promise<void> {
    const dirents = await readdir(currentDir);
    dirents.sort();
    for (const name of dirents) {
      // Skip dot-folders and hidden files locally before upload.
      if (name.startsWith('.')) {
        skippedCount += 1;
        continue;
      }
      const fullPath = path.join(currentDir, name);
      const st = await lstat(fullPath);
      // Never follow symlinks.
      if (st.isSymbolicLink()) {
        skippedCount += 1;
        continue;
      }
      const rel = prefix ? `${prefix}/${name}` : name;
      if (st.isDirectory()) {
        await walk(fullPath, rel);
        continue;
      }
      if (!st.isFile()) {
        skippedCount += 1;
        continue;
      }
      const isMain = rel.toLowerCase() === 'skill.md';
      if (!isMain && !isAllowedSkillFileName(name)) {
        skippedCount += 1;
        continue;
      }
      if (!isMain && companionCount >= MAX_SKILL_EXTRA_FILES) {
        skippedCount += 1;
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
  return { folderName, entries, totalBytes, skippedCount };
}
