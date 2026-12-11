import fs from 'node:fs/promises';
import os from 'node:os';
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

/** User-facing validation error from the local skill folder/zip picker or drop handler. */
export class SkillPickerError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'SkillPickerError';
  }
}

/** Resolved paths chosen through the main-process OS zip picker dialog. */
const pickedZipPaths = new Set<string>();

export function _clearPickedZipPathsForTests(): void {
  pickedZipPaths.clear();
}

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
    throw new SkillPickerError('Selected path is not a regular folder.');
  }

  const files: Record<string, string> = {};
  const skippedFiles: SkippedImportFile[] = [];
  let totalBytes = 0;
  let visited = 0;

  async function walk(currentDir: string, relPrefix: string): Promise<void> {
    let rawNames: Buffer[];
    try {
      rawNames = await fs.readdir(currentDir, { encoding: 'buffer' });
    } catch {
      if (relPrefix) {
        skippedFiles.push({ path: relPrefix, reason: 'could not be read' });
        return;
      }
      throw new SkillPickerError('Could not read that folder.');
    }
    rawNames.sort((a, b) => Buffer.compare(a, b));
    for (const rawName of rawNames) {
      visited += 1;
      if (visited > MAX_FOLDER_WALK_ENTRIES) {
        throw new SkillPickerError(
          `That's too big to import (more than ${MAX_FOLDER_WALK_ENTRIES.toLocaleString()} files).`
        );
      }
      let name: string;
      try {
        name = new TextDecoder('utf-8', { fatal: true }).decode(rawName);
      } catch {
        const displayName = rawName.toString('utf8');
        const badRelPath = relPrefix ? `${relPrefix}/${displayName}` : displayName;
        skippedFiles.push({ path: badRelPath, reason: 'name is not valid UTF-8' });
        continue;
      }
      const absPath = path.join(currentDir, name);
      const relPath = relPrefix ? `${relPrefix}/${name}` : name;
      let st;
      try {
        st = await fs.lstat(absPath);
      } catch {
        skippedFiles.push({ path: relPath, reason: 'could not be read' });
        continue;
      }

      if (st.isSymbolicLink()) {
        skippedFiles.push({ path: relPath, reason: 'link' });
        continue;
      }
      if (name.startsWith('.') || isHiddenSkillPath(relPath)) {
        skippedFiles.push({
          path: relPath,
          reason: st.isDirectory() ? 'hidden folder' : 'hidden file',
        });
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
        throw new SkillPickerError(
          `That folder is too big to upload (more than ${MAX_FOLDER_UPLOAD_BYTES / 1024} KB of skill files).`
        );
      }
      let raw: Buffer;
      try {
        raw = await fs.readFile(absPath);
      } catch {
        skippedFiles.push({ path: relPath, reason: 'could not be read' });
        continue;
      }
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

  const hasSkillMd = Object.keys(files).some(
    (p) => p.toLowerCase() === 'skill.md' || p.toLowerCase().endsWith('/skill.md')
  );
  if (!hasSkillMd) {
    throw new SkillPickerError("There's no SKILL.md in that folder.");
  }

  return {
    folderName: path.basename(dirPath) || 'imported-skill',
    files,
    skippedFiles,
    totalBytes,
  };
}

/**
 * Confine a renderer-supplied skill path to visible files/folders inside the
 * user's home directory, following the same model as `readAudioFileDataUrl`:
 * - Resolves `realpath` first so symlinks in parent directories are resolved
 *   before any check.
 * - Requires the resolved path to be strictly inside `homeDir`.
 * - Refuses any path where any segment below `homeDir` starts with `.`
 *   (including the root itself, e.g. `~/.ssh`).
 * - Optionally requires a `.zip` extension on the resolved path.
 */
export async function confineUserSkillPath(
  filePath: string,
  options?: { requireZip?: boolean; homeDir?: string }
): Promise<string> {
  if (!filePath || typeof filePath !== 'string') {
    throw new Error('Invalid skill path.');
  }
  const inputPath = path.resolve(filePath);
  const lst = await fs.lstat(inputPath);
  if (lst.isSymbolicLink()) {
    throw new Error('Symbolic links cannot be imported.');
  }

  const resolvedPath = await fs.realpath(inputPath);
  const resolvedHome = await fs.realpath(path.resolve(options?.homeDir ?? os.homedir()));
  const homePrefix = resolvedHome.endsWith(path.sep) ? resolvedHome : `${resolvedHome}${path.sep}`;
  if (!resolvedPath.startsWith(homePrefix)) {
    throw new Error(
      'Dropped skills must be inside your home directory. Use Choose a folder or Choose a zip instead.'
    );
  }

  const rel = path.relative(resolvedHome, resolvedPath);
  const segments = rel.split(path.sep).filter(Boolean);
  if (segments.length === 0 || segments.some((seg) => seg.startsWith('.'))) {
    throw new Error(
      'Hidden files and folders cannot be dropped here. Use Choose a folder or Choose a zip instead.'
    );
  }

  if (options?.requireZip && path.extname(resolvedPath).toLowerCase() !== '.zip') {
    throw new Error('Skill archive must be a .zip file.');
  }

  return resolvedPath;
}

async function validateZipFileStats(resolvedPath: string): Promise<PickedSkillZip> {
  if (path.extname(resolvedPath).toLowerCase() !== '.zip') {
    throw new Error('Skill archive must be a .zip file.');
  }
  const st = await fs.stat(resolvedPath);
  if (!st.isFile()) {
    throw new Error('Selected path is not a regular .zip file.');
  }
  if (st.size > MAX_ZIP_UPLOAD_BYTES) {
    throw new SkillPickerError(
      'That zip is too big to upload (more than 3.8 MB, or more than 5,000 files).'
    );
  }
  return {
    zipPath: resolvedPath,
    fileName: path.basename(resolvedPath),
    sizeBytes: st.size,
  };
}

/**
 * Validate a .zip chosen via the main-process OS dialog (`pickSkillZip`).
 * Because the user chose the path in the OS dialog, it is not confined to
 * home or non-hidden folders; it is remembered so `buildZipFormData` accepts
 * it when the renderer submits the import.
 */
export async function readPickedSkillZipSafe(filePath: string): Promise<PickedSkillZip> {
  if (!filePath || typeof filePath !== 'string') {
    throw new Error('Invalid skill path.');
  }
  const inputPath = path.resolve(filePath);
  const lst = await fs.lstat(inputPath);
  if (lst.isSymbolicLink()) {
    throw new Error('Symbolic links cannot be imported.');
  }
  if (!lst.isFile()) {
    throw new Error('Selected path is not a regular .zip file.');
  }
  const resolvedPath = await fs.realpath(inputPath);
  const checked = await validateZipFileStats(resolvedPath);
  pickedZipPaths.add(resolvedPath);
  return checked;
}

/**
 * Validate a local .zip file path before upload (`buildZipFormData`).
 * Paths remembered from the OS zip picker are accepted as-is (checking type
 * and size); any other path is confined to visible files under home.
 */
export async function readSkillZipSafe(
  filePath: string,
  options?: { homeDir?: string }
): Promise<PickedSkillZip> {
  if (!filePath || typeof filePath !== 'string') {
    throw new Error('Invalid skill path.');
  }
  const inputPath = path.resolve(filePath);
  const lst = await fs.lstat(inputPath);
  if (lst.isSymbolicLink()) {
    throw new Error('Symbolic links cannot be imported.');
  }
  const real = await fs.realpath(inputPath);
  if (pickedZipPaths.has(real)) {
    return validateZipFileStats(real);
  }
  const resolvedPath = await confineUserSkillPath(filePath, {
    requireZip: true,
    homeDir: options?.homeDir,
  });
  return validateZipFileStats(resolvedPath);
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
  filePath: string,
  options?: { homeDir?: string }
): Promise<
  { kind: 'folder'; picked: PickedSkillFolder } | { kind: 'zip'; picked: PickedSkillZip }
> {
  const resolvedPath = await confineUserSkillPath(filePath, { homeDir: options?.homeDir });
  const st = await fs.stat(resolvedPath);
  if (st.isDirectory()) {
    const rootEntries = await fs.readdir(resolvedPath);
    const skillMdName = rootEntries.find((name) => name.toLowerCase() === 'skill.md');
    if (!skillMdName) {
      throw new Error('Dropped folder must contain a SKILL.md file at its root.');
    }
    const skillMdStat = await fs.lstat(path.join(resolvedPath, skillMdName));
    if (skillMdStat.isSymbolicLink() || !skillMdStat.isFile()) {
      throw new Error('Dropped folder must contain a SKILL.md file at its root.');
    }
    return { kind: 'folder', picked: await readSkillFolderSafe(resolvedPath) };
  }
  if (st.isFile() && path.extname(resolvedPath).toLowerCase() === '.zip') {
    return { kind: 'zip', picked: await readSkillZipSafe(resolvedPath, options) };
  }
  throw new Error('Drop a folder or a .zip archive.');
}
