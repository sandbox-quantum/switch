/**
 * Companion file validation and safe web folder picker filtering.
 * Mirrors `core/switch_core/skill_validation.py` and `design.md` copy.
 */

export const MAX_SKILL_BYTES = 64 * 1024;
export const MAX_SKILL_EXTRA_FILES = 20;
export const MAX_SKILL_TOTAL_BYTES = 256 * 1024;
export const MAX_FOLDER_UPLOAD_BYTES = 512 * 1024;
export const MAX_ZIP_UPLOAD_BYTES = 25 * 1024 * 1024;

export const ALLOWED_SKILL_FILE_EXTENSIONS = new Set([
  ".md",
  ".markdown",
  ".txt",
  ".json",
  ".yaml",
  ".yml",
  ".toml",
  ".csv",
  ".tsv",
  ".xml",
  ".sql",
  ".graphql",
  ".gql",
  ".proto",
  ".cfg",
  ".ini",
  ".conf",
  ".rst",
  ".adoc",
  ".tex",
]);

export const ALLOWED_SKILL_EXTENSIONLESS_NAMES = new Set([
  "LICENSE",
  "README",
  "CHANGELOG",
  "NOTICE",
  "AUTHORS",
]);

export const SCRIPT_SKILL_FILE_EXTENSIONS = new Set([".sh", ".py", ".js", ".ps1"]);

const WINDOWS_RESERVED_NAMES = new Set([
  "CON",
  "PRN",
  "AUX",
  "NUL",
  "COM1",
  "COM2",
  "COM3",
  "COM4",
  "COM5",
  "COM6",
  "COM7",
  "COM8",
  "COM9",
  "LPT1",
  "LPT2",
  "LPT3",
  "LPT4",
  "LPT5",
  "LPT6",
  "LPT7",
  "LPT8",
  "LPT9",
]);

const OS_INVALID_CHARS_RE = /[<>:"|?*\x00-\x1f]/;

export function getFileExtension(basename: string): string {
  const dot = basename.lastIndexOf(".");
  if (dot <= 0) return "";
  return basename.slice(dot).toLowerCase();
}

export function isAllowedSkillFileName(basename: string): boolean {
  if (!basename.includes(".")) {
    return ALLOWED_SKILL_EXTENSIONLESS_NAMES.has(basename.toUpperCase());
  }
  return ALLOWED_SKILL_FILE_EXTENSIONS.has(getFileExtension(basename));
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function formatSkillBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  return `${Math.max(1, Math.round(kb))} KB`;
}

export function validateCompanionFilePath(
  rawPath: string,
  otherPaths: readonly string[],
): string | null {
  const trimmed = rawPath.trim();
  if (!trimmed) {
    return "Give the file a name.";
  }
  if (trimmed.startsWith("/") || trimmed.endsWith("/") || trimmed.includes("\\")) {
    return 'Names can\'t start or end with "/" or contain "\\".';
  }
  const segments = trimmed.split("/");
  if (segments.some((s) => !s || s === "." || s === "..")) {
    return 'Use "/" for folders without empty or ".." segments.';
  }
  if (trimmed.toLowerCase() === "skill.md") {
    return "SKILL.md is the main file. Choose another name.";
  }
  for (const seg of segments) {
    if (seg.startsWith(".")) {
      return "Names can't start with a dot (.github, .env).";
    }
    if (OS_INVALID_CHARS_RE.test(seg) || seg.endsWith(".") || seg.endsWith(" ")) {
      return 'Names can\'t contain < > : " | ? * or end with a dot or space.';
    }
    const stem = seg.split(".", 1)[0].toUpperCase();
    if (WINDOWS_RESERVED_NAMES.has(stem)) {
      return `"${seg}" is reserved on Windows. Choose another name.`;
    }
  }
  const basename = segments[segments.length - 1];
  if (!isAllowedSkillFileName(basename)) {
    const ext = getFileExtension(basename);
    if (SCRIPT_SKILL_FILE_EXTENSIONS.has(ext)) {
      return "Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv. Scripts can't be added yet.";
    }
    return "Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv.";
  }
  const lower = trimmed.toLowerCase();
  for (const other of otherPaths) {
    if (other.toLowerCase() === lower) {
      return `There's already a file called ${other}. Names can't differ only in capitals.`;
    }
    if (other.toLowerCase().startsWith(`${lower}/`)) {
      return `"${trimmed}" is already a folder, so it can't also be a file.`;
    }
    if (lower.startsWith(`${other.toLowerCase()}/`)) {
      return `"${other}" is already a file, so it can't also be a folder.`;
    }
  }
  return null;
}

export interface WebFolderPickEntry {
  path: string;
  file: File;
}

export interface WebFolderFilterResult {
  folderName: string;
  entries: WebFolderPickEntry[];
  skippedLocally: number;
  totalBytes: number;
}

/**
 * Filter a browser folder picker selection (`webkitdirectory` or dropped files)
 * locally before uploading: skips dot-folders/hidden files, enforces the
 * allowlist, and caps total size at 512 KB.
 */
export function filterWebFolderFiles(files: readonly File[]): WebFolderFilterResult {
  const entries: WebFolderPickEntry[] = [];
  let skippedLocally = 0;
  let totalBytes = 0;
  let companionCount = 0;
  let folderName = "imported-skill";

  for (const file of files) {
    const rawRel =
      (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    const cleaned = rawRel.replace(/\\/g, "/").replace(/^\/+/, "");
    const parts = cleaned.split("/").filter(Boolean);
    if (parts.length === 0) continue;
    if (parts.length >= 2 && folderName === "imported-skill") {
      folderName = parts[0];
    }
    // Strip the top-level chosen folder name when checking dot-folders inside it.
    const innerParts = parts.length >= 2 ? parts.slice(1) : parts;
    if (innerParts.some((seg) => seg.startsWith("."))) {
      skippedLocally += 1;
      continue;
    }
    const rel = innerParts.join("/");
    const basename = innerParts[innerParts.length - 1];
    const isMain = rel.toLowerCase() === "skill.md";
    if (!isMain && !isAllowedSkillFileName(basename)) {
      skippedLocally += 1;
      continue;
    }
    if (!isMain && companionCount >= MAX_SKILL_EXTRA_FILES) {
      skippedLocally += 1;
      continue;
    }
    if (totalBytes + file.size > MAX_FOLDER_UPLOAD_BYTES) {
      throw new Error(
        "That folder is too big to upload (more than 512 KB of skill files).",
      );
    }
    totalBytes += file.size;
    if (!isMain) {
      companionCount += 1;
    }
    entries.push({ path: rel, file });
  }

  return { folderName, entries, skippedLocally, totalBytes };
}
