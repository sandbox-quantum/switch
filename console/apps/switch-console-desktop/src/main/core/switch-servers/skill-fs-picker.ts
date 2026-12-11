import fs from 'node:fs/promises';
import path from 'node:path';
import {
  MAX_FOLDER_UPLOAD_BYTES,
  MAX_SKILL_TOTAL_BYTES,
  MAX_ZIP_UPLOAD_BYTES,
  hasOsInvalidSkillSegment,
  isAllowedSkillFilePath,
  isHiddenSkillPath,
  isScriptSkillExtension,
} from '@shared/core/skills/validation';
import type {
  PickedCompanionFiles,
  PickedSkillFolder,
  PickedSkillZip,
  SkippedImportFile,
} from '@shared/core/switch-servers/skills';

const MAX_FOLDER_WALK_ENTRIES = 5_000;

function decodeUtf8Text(buf: Buffer): string | null {
  if (buf.includes(0)) return null;
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buf);
  } catch {
    return null;
  }
}

/**
 * Safely read a local folder for skill import:
 * - Uses `lstat` so symlinks are never followed and are recorded in `skippedFiles`.
 * - Skips dot-folders (`.git`, `.env`, etc.) without descending into them.
 * - Filters disallowed file types, OS-invalid segments, and non-UTF-8 binaries locally.
 * - Enforces the 512 KB folder upload cap locally before sending anything to the server.
 */
export async function readSkillFolderSafe(dirPath: string): Promise<PickedSkillFolder> {
  const rootStat = await fs.lstat(dirPath);
  if (!rootStat.isDirectory() || rootStat.isSymbolicLink()) {
    throw new Error('Selected path is not a regular folder.');
  }

  const files: Record<string, string> = {};
  const skippedFiles: SkippedImportFile[] = [];
  let totalBytes = 0;
  let visited = 0;

  async function walk(currentDir: string, relPrefix: string): Promise<void> {
    const names = (await fs.readdir(currentDir)).sort();
    for (const name of names) {
      visited += 1;
      if (visited > MAX_FOLDER_WALK_ENTRIES) {
        throw new Error(
          `That's too big to import (more than ${MAX_FOLDER_WALK_ENTRIES.toLocaleString()} files).`
        );
      }
      const absPath = path.join(currentDir, name);
      const relPath = relPrefix ? `${relPrefix}/${name}` : name;
      const st = await fs.lstat(absPath);

      if (st.isSymbolicLink()) {
        skippedFiles.push({ path: relPath, reason: 'link' });
        continue;
      }
      if (name.startsWith('.') || isHiddenSkillPath(relPath)) {
        skippedFiles.push({ path: relPath, reason: 'hidden folder' });
        continue;
      }
      if (st.isDirectory()) {
        await walk(absPath, relPath);
        continue;
      }
      if (!st.isFile()) {
        continue;
      }
      if (hasOsInvalidSkillSegment(relPath)) {
        skippedFiles.push({ path: relPath, reason: 'name not allowed on every computer' });
        continue;
      }
      const isMain =
        relPath.toLowerCase() === 'skill.md' || relPath.toLowerCase().endsWith('/skill.md');
      if (!isMain && !isAllowedSkillFilePath(relPath)) {
        skippedFiles.push({ path: relPath, reason: 'not a text file type skills allow' });
        continue;
      }
      if (st.size > MAX_FOLDER_UPLOAD_BYTES || totalBytes + st.size > MAX_FOLDER_UPLOAD_BYTES) {
        throw new Error(
          `That folder is too big to upload (more than ${MAX_FOLDER_UPLOAD_BYTES / 1024} KB of skill files).`
        );
      }
      const raw = await fs.readFile(absPath);
      const text = decodeUtf8Text(raw);
      if (text === null) {
        skippedFiles.push({ path: relPath, reason: 'not plain text' });
        continue;
      }
      totalBytes += raw.byteLength;
      files[relPath] = text;
    }
  }

  await walk(dirPath, '');

  return {
    folderName: path.basename(dirPath) || 'imported-skill',
    files,
    skippedFiles,
    totalBytes,
  };
}

/** Validate a local .zip file path before upload (no symlinks, <= 4 MB under gateway BodyLimit). */
export async function readSkillZipSafe(filePath: string): Promise<PickedSkillZip> {
  const st = await fs.lstat(filePath);
  if (st.isSymbolicLink() || !st.isFile()) {
    throw new Error('Selected path is not a regular .zip file.');
  }
  if (st.size > MAX_ZIP_UPLOAD_BYTES) {
    throw new Error('That zip is too big to upload (more than 4 MB, or more than 5,000 files).');
  }
  return {
    zipPath: filePath,
    fileName: path.basename(filePath),
    sizeBytes: st.size,
  };
}

/** Safely read companion files chosen via "Add files…" (flat filenames, no symlinks). */
export async function readCompanionFilesSafe(filePaths: string[]): Promise<PickedCompanionFiles> {
  const added: Record<string, string> = {};
  const refused: SkippedImportFile[] = [];

  for (const filePath of filePaths) {
    const fileName = path.basename(filePath);
    const st = await fs.lstat(filePath);
    if (st.isSymbolicLink() || !st.isFile()) {
      refused.push({ path: fileName, reason: 'link or unsupported file.' });
      continue;
    }
    if (fileName.toLowerCase() === 'skill.md') {
      refused.push({ path: fileName, reason: 'SKILL.md is the main file.' });
      continue;
    }
    if (!isAllowedSkillFilePath(fileName)) {
      refused.push({
        path: fileName,
        reason: isScriptSkillExtension(fileName)
          ? "skills can only hold text files. Scripts can't be added yet."
          : 'skills can only hold text files.',
      });
      continue;
    }
    if (st.size > MAX_SKILL_TOTAL_BYTES) {
      refused.push({
        path: fileName,
        reason: `${Math.ceil(st.size / 1024)} KB would take the skill over 256 KB.`,
      });
      continue;
    }
    const raw = await fs.readFile(filePath);
    const text = decodeUtf8Text(raw);
    if (text === null) {
      refused.push({ path: fileName, reason: "it isn't plain text." });
      continue;
    }
    added[fileName] = text;
  }

  return { added, refused };
}

export async function readDroppedSkillPath(
  filePath: string
): Promise<
  { kind: 'folder'; picked: PickedSkillFolder } | { kind: 'zip'; picked: PickedSkillZip }
> {
  const st = await fs.lstat(filePath);
  if (st.isSymbolicLink()) {
    throw new Error('Symbolic links cannot be imported.');
  }
  if (st.isDirectory()) {
    return { kind: 'folder', picked: await readSkillFolderSafe(filePath) };
  }
  if (st.isFile() && filePath.toLowerCase().endsWith('.zip')) {
    return { kind: 'zip', picked: await readSkillZipSafe(filePath) };
  }
  throw new Error('Drop a folder or a .zip archive.');
}
