/**
 * Safe local folder reader for Console skill imports.
 * Confines the root path inside the user's home folder, uses `lstat` (never
 * follows symlinks), skips dot-folders/hidden files and unreadable entries
 * without aborting the whole walk, requires a SKILL.md before upload, and
 * enforces server-configured limits locally before upload.
 */

import { constants as fsConstants } from 'node:fs';
import { lstat, open, readdir } from 'node:fs/promises';
import path from 'node:path';
import {
  DEFAULT_SKILL_LIMITS,
  formatSkillBytes,
  hasRootOrWrapperSkillMd,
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

function isPotentialMainSkillMd(rel: string): boolean {
  const lower = rel.toLowerCase();
  if (lower === 'skill.md') return true;
  const parts = lower.split('/');
  return parts.length === 2 && parts[1] === 'skill.md';
}

export class SkillFileTooLargeError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'SkillFileTooLargeError';
  }
}

const READ_CHUNK_BYTES = 64 * 1024;

export async function readRegularFileNoFollow(
  filePath: string,
  opts?: { maxBytes?: number; tooLargeMessage?: string }
): Promise<Buffer> {
  const flags = fsConstants.O_RDONLY | (fsConstants.O_NOFOLLOW ?? 0);
  const fh = await open(filePath, flags);
  try {
    const st = await fh.stat();
    if (!st.isFile()) {
      throw new Error('Not a regular file.');
    }
    const tooLargeMessage = opts?.tooLargeMessage ?? 'File is too large.';
    if (opts?.maxBytes !== undefined) {
      if (st.size > opts.maxBytes) {
        throw new SkillFileTooLargeError(tooLargeMessage);
      }
      const chunks: Buffer[] = [];
      let total = 0;
      const cap = opts.maxBytes;
      while (true) {
        // Read at most one byte past `cap` so concurrent file growth cannot
        // allocate unbounded memory before tripping the size limit.
        const toRead = Math.min(READ_CHUNK_BYTES, cap - total + 1);
        const buf = Buffer.allocUnsafe(toRead);
        const { bytesRead } = await fh.read(buf, 0, toRead, null);
        if (bytesRead === 0) break;
        total += bytesRead;
        if (total > cap) {
          throw new SkillFileTooLargeError(tooLargeMessage);
        }
        chunks.push(bytesRead === toRead ? buf : buf.subarray(0, bytesRead));
      }
      return chunks.length === 1 ? chunks[0] : Buffer.concat(chunks, total);
    }
    return await fh.readFile();
  } finally {
    await fh.close();
  }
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
    allowPickedFolder: true,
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
      const isMain = isPotentialMainSkillMd(rel);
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
      const folderTooLargeMsg = `That folder is too big to upload (more than ${formatSkillBytes(limits.uploadMaxBytes)}).`;
      if (totalBytes + st.size > limits.uploadMaxBytes) {
        throw new SkillFileTooLargeError(folderTooLargeMsg);
      }
      let data: Buffer;
      try {
        data = await readRegularFileNoFollow(fullPath, {
          maxBytes: limits.uploadMaxBytes - totalBytes,
          tooLargeMessage: folderTooLargeMsg,
        });
      } catch (err) {
        if (err instanceof SkillFileTooLargeError) {
          throw err;
        }
        skippedFiles.push({ path: rel, reason: 'unreadable file' });
        continue;
      }
      if (totalBytes + data.length > limits.uploadMaxBytes) {
        throw new SkillFileTooLargeError(folderTooLargeMsg);
      }
      totalBytes += data.length;
      if (!isMain) {
        companionCount += 1;
      }
      entries.push({ relativePath: rel, data });
    }
  }

  await walk(confinedDir, '');
  if (entries.length === 0 || !hasRootOrWrapperSkillMd(entries.map((e) => e.relativePath))) {
    throw new Error("There's no SKILL.md in that folder.");
  }
  return { folderName, entries, skippedFiles };
}
