/**
 * Shared skill companion file validation, limits, and error formatting.
 * Mirrors `core/switch_core/skill_validation.py` and `skill_limits.py` so Console
 * and the web dashboard share one copy of the allowlist, cross-OS path checks,
 * limits fallback, and copy.
 */

export type SkillLimits = {
  uploadMaxBytes: number;
  maxSkillBytes: number;
  maxFileBytes: number;
  maxTotalBytes: number;
  maxExtraFiles: number;
  maxSkillsPerAgent: number;
  /** The most skills one room may hold; absent from a server without skills on rooms. */
  maxSkillsPerRoom?: number;
};

export const DEFAULT_SKILL_LIMITS: SkillLimits = {
  uploadMaxBytes: 25 * 1024 * 1024,
  maxSkillBytes: 64 * 1024,
  maxFileBytes: 64 * 1024,
  maxTotalBytes: 256 * 1024,
  maxExtraFiles: 20,
  maxSkillsPerAgent: 16,
};

export const MAX_SKILL_PATH_SEGMENT_BYTES = 255;
export const MAX_SKILL_PATH_TOTAL_BYTES = 512;
export const MAX_FOLDER_WALK_ENTRIES = 5000;

export type SkillLocallySkippedFile = {
  path: string;
  reason: string;
};

export const SCRIPT_SKILL_FILE_EXTENSIONS = new Set(['.sh', '.py', '.js', '.ps1']);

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
  ...SCRIPT_SKILL_FILE_EXTENSIONS,
]);

export const ALLOWED_SKILL_EXTENSIONLESS_NAMES = new Set([
  'LICENSE',
  'README',
  'CHANGELOG',
  'NOTICE',
  'AUTHORS',
]);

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
const FORBIDDEN_UNICODE_RE = /[\p{Cc}\p{Cf}\u007f\u00a0\u2028\u2029\u3164]/u;

export function getFileExtension(basename: string): string {
  const dot = basename.lastIndexOf('.');
  if (dot <= 0) return '';
  return basename.slice(dot).toLowerCase();
}

export function isExecutableSkillFile(relPath: string): boolean {
  const basename = relPath.split('/').pop() ?? relPath;
  return SCRIPT_SKILL_FILE_EXTENSIONS.has(getFileExtension(basename));
}

export function isAllowedSkillFileName(basename: string): boolean {
  if (!basename.includes('.')) {
    return ALLOWED_SKILL_EXTENSIONLESS_NAMES.has(basename.toUpperCase());
  }
  return ALLOWED_SKILL_FILE_EXTENSIONS.has(getFileExtension(basename));
}

/** Return true if a list of normalized relative paths has a root SKILL.md
 * or a single top-level wrapper folder containing SKILL.md. */
export function hasRootOrWrapperSkillMd(paths: readonly string[]): boolean {
  if (paths.some((p) => p.toLowerCase() === 'skill.md')) return true;
  if (paths.length === 0) return false;
  const topDirs = new Set<string>();
  for (const p of paths) {
    const slash = p.indexOf('/');
    if (slash === -1) return false;
    topDirs.add(p.slice(0, slash));
    if (topDirs.size > 1) return false;
  }
  return paths.some((p) => p.slice(p.indexOf('/') + 1).toLowerCase() === 'skill.md');
}

/** Return true if `path` is the skill's main SKILL.md (either at root or directly
 * inside a single top-level wrapper folder). */
export function isMainSkillMdInFolder(path: string, allPaths: readonly string[]): boolean {
  if (path.toLowerCase() === 'skill.md') return true;
  const slash = path.indexOf('/');
  if (slash === -1) return false;
  if (path.slice(slash + 1).toLowerCase() !== 'skill.md') return false;
  if (allPaths.some((p) => p.toLowerCase() === 'skill.md')) return false;
  const rootDir = path.slice(0, slash);
  return allPaths.every((p) => p.startsWith(`${rootDir}/`));
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function formatSkillBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${Math.max(1, Math.round(kb))} KB`;
  const mb = kb / 1024;
  return Number.isInteger(mb) ? `${mb} MB` : `${mb.toFixed(1)} MB`;
}

const CASEFOLD_MAP: Record<string, string> = {
  ß: 'ss',
  ẞ: 'ss',
  ﬀ: 'ff',
  ﬁ: 'fi',
  ﬂ: 'fl',
  ﬃ: 'ffi',
  ﬄ: 'ffl',
  ﬅ: 'st',
  ﬆ: 'st',
};
const CASEFOLD_RE = /[ßẞﬀﬁﬂﬃﬄﬅﬆ]/g;

/** Normalize a relative path for Unicode- and case-insensitive collision checks
 * matching Python's `unicodedata.normalize("NFC", path).casefold()`. */
export function pathCollisionKey(path: string): string {
  return path
    .normalize('NFC')
    .replace(CASEFOLD_RE, (ch) => CASEFOLD_MAP[ch] ?? ch)
    .toLowerCase();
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
  if (segments[0]?.toLowerCase() === 'skill.md') {
    return "SKILL.md is the main file, so it can't also be a folder.";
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
      if (FORBIDDEN_UNICODE_RE.test(seg)) {
        return "Names can't contain hidden, directional, or control characters.";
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
      return 'Skills can only hold text and script files, such as .md, .txt, .json, .yaml, .sh or .py.';
    }
  }

  const key = pathCollisionKey(trimmed);
  for (const other of otherPaths) {
    const otherKey = pathCollisionKey(other);
    if (otherKey === key) {
      return `There's already a file called ${other}. Names can't differ only in capitals or accents.`;
    }
    if (otherKey.startsWith(`${key}/`)) {
      return `"${trimmed}" is already a folder, so it can't also be a file.`;
    }
    if (key.startsWith(`${otherKey}/`)) {
      return `"${other}" is already a file, so it can't also be a folder.`;
    }
  }

  return null;
}

/**
 * Extract a plain-language message from a skill API error, unwrapping
 * Electron IPC prefixes and FastAPI `Switch gateway returned NNN: {"detail": ...}`
 * envelopes so raw status lines and JSON are never shown to the user.
 */
export function formatSkillApiError(err: unknown, fallback = 'Something went wrong.'): string {
  if (err && typeof err === 'object') {
    const maybeData = (err as { data?: { detail?: unknown } }).data;
    if (typeof maybeData?.detail === 'string' && maybeData.detail.trim()) {
      return maybeData.detail.trim();
    }
    const maybeDetail = (err as { detail?: unknown }).detail;
    if (typeof maybeDetail === 'string' && maybeDetail.trim()) {
      return maybeDetail.trim();
    }
  }
  const raw = err instanceof Error ? err.message : typeof err === 'string' ? err : '';
  let msg = raw.trim();
  if (!msg) return fallback;
  msg = msg.replace(/^Error invoking remote method '[^']+':\s*(Error:\s*)?/i, '');
  msg = msg.replace(/^Could not read skill source:\s*/i, '');
  const gwMatch = msg.match(/^Switch gateway returned \d{3}:\s*([\s\S]+)$/i);
  if (gwMatch) {
    const body = gwMatch[1].trim();
    try {
      const parsed = JSON.parse(body) as { detail?: unknown };
      if (typeof parsed.detail === 'string' && parsed.detail.trim()) {
        return parsed.detail.trim();
      }
      if (Array.isArray(parsed.detail) && parsed.detail.length > 0) {
        const first = parsed.detail[0] as { msg?: unknown } | null;
        if (typeof first?.msg === 'string' && first.msg.trim()) {
          return first.msg.trim().replace(/^Value error,\s*/i, '');
        }
      }
      if (parsed.detail && typeof parsed.detail === 'object') {
        const inner = parsed.detail as { message?: unknown };
        if (typeof inner.message === 'string' && inner.message.trim()) {
          return inner.message.trim();
        }
      }
    } catch {
      // Not JSON — fall through to cleaned body
    }
    msg = body;
  }
  msg = msg.replace(/\s*\(HTTP \d{3}\)\s*$/i, '');
  return msg.trim() || fallback;
}

export const UNSUPPORTED_SKILL_FILE_MESSAGE =
  'Only a folder, a .zip archive, or a .md skill file can be imported.';

/** How a single picked or dropped file is imported: a `.zip` archive, a lone
 * skill `.md` file (stored as SKILL.md), or neither. */
export function classifySkillImportFile(name: string): 'zip' | 'md' | null {
  const lower = name.toLowerCase();
  if (lower.endsWith('.zip')) return 'zip';
  if (lower.endsWith('.md')) return 'md';
  return null;
}

/** Step 1 error for a lone skill .md bigger than a SKILL.md may be. */
export function skillFileTooBigMessage(maxSkillBytes: number): string {
  return `That file is too big for a skill (more than ${formatSkillBytes(maxSkillBytes)}).`;
}
