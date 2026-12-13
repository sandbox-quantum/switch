/**
 * Shared skill companion file validation, limits, and error formatting.
 * Mirrors `core/switch_core/skill_validation.py` so Console and the web dashboard
 * share one copy of the allowlist, cross-OS path checks, and copy.
 */

export const MAX_SKILL_BYTES = 64 * 1024;
export const MAX_SKILL_EXTRA_FILES = 20;
export const MAX_SKILL_TOTAL_BYTES = 256 * 1024;
export const MAX_SKILL_PATH_SEGMENT_BYTES = 255;
export const MAX_SKILL_PATH_TOTAL_BYTES = 512;
export const MAX_FOLDER_UPLOAD_BYTES = 512 * 1024;
export const MAX_ZIP_UPLOAD_BYTES = 25 * 1024 * 1024;
export const MAX_FOLDER_WALK_ENTRIES = 5000;
export const SKILL_IMPORT_TIMEOUT_MS = 60_000;

export type SkillLocallySkippedFile = {
  path: string;
  reason: string;
};

export const ALLOWED_SKILL_FILE_EXTENSIONS = new Set([
  '.md',
  '.markdown',
  '.txt',
  '.json',
  '.yaml',
  '.yml',
  '.toml',
  '.csv',
  '.tsv',
  '.xml',
  '.sql',
  '.graphql',
  '.gql',
  '.proto',
  '.cfg',
  '.ini',
  '.conf',
  '.rst',
  '.adoc',
  '.tex',
]);

export const ALLOWED_SKILL_EXTENSIONLESS_NAMES = new Set([
  'LICENSE',
  'README',
  'CHANGELOG',
  'NOTICE',
  'AUTHORS',
]);

export const SCRIPT_SKILL_FILE_EXTENSIONS = new Set(['.sh', '.py', '.js', '.ps1']);

const WINDOWS_RESERVED_NAMES = new Set([
  'CON',
  'PRN',
  'AUX',
  'NUL',
  'COM1',
  'COM2',
  'COM3',
  'COM4',
  'COM5',
  'COM6',
  'COM7',
  'COM8',
  'COM9',
  'LPT1',
  'LPT2',
  'LPT3',
  'LPT4',
  'LPT5',
  'LPT6',
  'LPT7',
  'LPT8',
  'LPT9',
]);

const OS_INVALID_CHARS_RE = /[<>:"|?*\x00-\x1f]/;

export function getFileExtension(basename: string): string {
  const dot = basename.lastIndexOf('.');
  if (dot <= 0) return '';
  return basename.slice(dot).toLowerCase();
}

export function isAllowedSkillFileName(basename: string): boolean {
  if (!basename.includes('.')) {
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

/**
 * Validate a companion file path for the skill editor.
 * Returns an error string or `null` if valid.
 */
export function validateCompanionFilePath(
  rawPath: string,
  otherPaths: readonly string[],
  opts?: { allowExistingPath?: boolean }
): string | null {
  const trimmed = rawPath.trim();
  if (!trimmed) {
    return 'Give the file a name.';
  }
  if (trimmed.startsWith('/') || trimmed.endsWith('/') || trimmed.includes('\\')) {
    return 'Names can\'t start or end with "/" or contain "\\".';
  }
  const segments = trimmed.split('/');
  if (segments.some((s) => !s || s === '.' || s === '..')) {
    return 'Use "/" for folders without empty or ".." segments.';
  }
  if (trimmed.toLowerCase() === 'skill.md') {
    return 'SKILL.md is the main file. Choose another name.';
  }

  if (!opts?.allowExistingPath) {
    if (utf8ByteLength(trimmed) > MAX_SKILL_PATH_TOTAL_BYTES) {
      return `"${trimmed}" is too long (max ${MAX_SKILL_PATH_TOTAL_BYTES} bytes).`;
    }
    for (const seg of segments) {
      if (utf8ByteLength(seg) > MAX_SKILL_PATH_SEGMENT_BYTES) {
        return `"${trimmed}" has a path component longer than ${MAX_SKILL_PATH_SEGMENT_BYTES} bytes.`;
      }
      if (seg.startsWith('.')) {
        return "Names can't start with a dot (.github, .env).";
      }
      if (OS_INVALID_CHARS_RE.test(seg) || seg.endsWith('.') || seg.endsWith(' ')) {
        return 'Names can\'t contain < > : " | ? * or end with a dot or space.';
      }
      const stem = seg.split('.', 1)[0].toUpperCase();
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
      return 'Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv.';
    }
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

const TRUST_BLOCKED_HEADLINE = 'Switch Trust stopped this skill, so nothing was saved.';

/**
 * Strip transport noise (such as `(HTTP 400)` or `"Could not read skill source"`)
 * from skill API errors so the UI shows plain-language copy.
 */
export function formatSkillApiError(err: unknown, fallback = 'Something went wrong.'): string {
  const raw = err instanceof Error ? err.message : typeof err === 'string' ? err : '';
  let msg = raw.trim();
  if (!msg) return fallback;
  msg = msg.replace(/^Error invoking remote method '[^']+':\s*(Error:\s*)?/i, '');
  msg = msg.replace(/^Could not read skill source:\s*/i, '');
  msg = msg.replace(/\s*\(HTTP \d{3}\)\s*$/i, '');
  return msg.trim() || fallback;
}

export function splitTrustBlockedError(message: string): { headline: string; body: string } | null {
  if (!message.startsWith(TRUST_BLOCKED_HEADLINE)) {
    return null;
  }
  const rest = message.slice(TRUST_BLOCKED_HEADLINE.length).trim();
  return { headline: TRUST_BLOCKED_HEADLINE, body: rest };
}
