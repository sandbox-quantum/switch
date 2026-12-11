import type { SkillFrontmatter } from './types';

type BlockScalarStyle = 'literal' | 'folded';

/** Validate a skill name: lowercase, hyphens, 1-64 chars */
export function isValidSkillName(name: string): boolean {
  return /^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]?$/.test(name) && !name.includes('--');
}

/** Parse YAML frontmatter from SKILL.md content */
export function parseFrontmatter(content: string): {
  frontmatter: SkillFrontmatter;
  body: string;
} {
  const match = content.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$/);
  if (!match) {
    return {
      frontmatter: { name: '', description: '' },
      body: content,
    };
  }

  const yamlBlock = match[1];
  const body = match[2];
  const frontmatter: Record<string, string> = {};
  const lines = yamlBlock.split('\n');

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const colonIdx = line.indexOf(':');
    if (colonIdx === -1) continue;
    const key = line.slice(0, colonIdx).trim();
    let value = line.slice(colonIdx + 1).trim();
    const blockScalarStyle = getBlockScalarStyle(value);
    if (blockScalarStyle) {
      const { value: blockValue, nextIndex } = parseBlockScalar(lines, i, blockScalarStyle);
      value = blockValue;
      i = nextIndex;
    } else {
      value = unquoteYamlValue(value);
    }
    if (key) {
      frontmatter[key] = value;
    }
  }

  return {
    frontmatter: {
      name: frontmatter['name'] || '',
      description: frontmatter['description'] || '',
      license: frontmatter['license'],
      compatibility: frontmatter['compatibility'],
      'allowed-tools': frontmatter['allowed-tools'],
    },
    body,
  };
}

function getBlockScalarStyle(value: string): BlockScalarStyle | null {
  if (/^\|[+-]?$/.test(value)) return 'literal';
  if (/^>[+-]?$/.test(value)) return 'folded';
  return null;
}

function parseBlockScalar(
  lines: string[],
  headerIndex: number,
  style: BlockScalarStyle
): { value: string; nextIndex: number } {
  const headerIndent = countIndent(lines[headerIndex]);
  const blockLines: string[] = [];
  let nextIndex = headerIndex;

  for (let i = headerIndex + 1; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim() && countIndent(line) <= headerIndent) break;
    blockLines.push(line);
    nextIndex = i;
  }

  const contentIndent = Math.min(
    ...blockLines.filter((line) => line.trim()).map((line) => countIndent(line))
  );
  const normalizedLines = blockLines.map((line) =>
    Number.isFinite(contentIndent) ? line.slice(contentIndent) : ''
  );

  if (style === 'folded') {
    return {
      value: normalizedLines.join(' ').replace(/\s+/g, ' ').trim(),
      nextIndex,
    };
  }

  return { value: normalizedLines.join('\n').trim(), nextIndex };
}

function countIndent(line: string): number {
  const match = line.match(/^\s*/);
  return match ? match[0].length : 0;
}

function unquoteYamlValue(value: string): string {
  const wasDoubleQuoted = value.startsWith('"') && value.endsWith('"');
  const wasSingleQuoted = value.startsWith("'") && value.endsWith("'");
  if (wasDoubleQuoted) return value.slice(1, -1).replace(/\\"/g, '"').replace(/\\\\/g, '\\');
  if (wasSingleQuoted) return value.slice(1, -1).replace(/''/g, "'");
  return value;
}

function escapeYamlDoubleQuoted(s: string): string {
  return s.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

export function generateSkillMd(name: string, description: string, body?: string): string {
  const escapedName = escapeYamlDoubleQuoted(name);
  const escapedDesc = escapeYamlDoubleQuoted(description);
  const defaultBody = `# ${name}\n\n${description}\n`;
  const content = body && body.trim() ? body.trim() : defaultBody;
  return `---
name: "${escapedName}"
description: "${escapedDesc}"
---

${content}
`;
}

export const MAX_SKILL_BYTES = 64 * 1024;
export const MAX_SKILL_EXTRA_FILES = 20;
export const MAX_SKILL_TOTAL_BYTES = 256 * 1024;
export const MAX_SKILL_FILE_PATH_CHARS = 200;
export const MAX_SKILL_FILE_SEGMENT_BYTES = 255;
export const MAX_FOLDER_UPLOAD_BYTES = 512 * 1024;
export const MAX_ZIP_UPLOAD_BYTES = 3_800_000;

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

const SCRIPT_EXTENSIONS = new Set(['.sh', '.py', '.js', '.ts', '.ps1', '.bat', '.cmd']);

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

export function skillPathCollisionKey(relPath: string): string {
  // Match Python's str.casefold() for case-folding pairs like ß / SS.
  return relPath.normalize('NFC').toUpperCase().toLowerCase();
}

export function isHiddenSkillPath(relPath: string): boolean {
  return relPath.split('/').some((seg) => seg.startsWith('.'));
}

export function hasOsInvalidSkillSegment(relPath: string): boolean {
  for (const seg of relPath.split('/')) {
    if (!seg) return true;
    if (seg.endsWith('.') || seg.endsWith(' ')) return true;
    if (OS_INVALID_CHARS_RE.test(seg)) return true;
    const stem = seg.split('.', 1)[0].toUpperCase();
    if (WINDOWS_RESERVED_NAMES.has(stem)) return true;
  }
  return false;
}

export function getSkillFileExtension(relPath: string): string {
  const base = relPath.split('/').pop() ?? '';
  const dotIdx = base.lastIndexOf('.');
  if (dotIdx <= 0) return '';
  return base.slice(dotIdx).toLowerCase();
}

export function isAllowedSkillFilePath(relPath: string): boolean {
  const base = relPath.split('/').pop() ?? '';
  if (!base) return false;
  if (!base.includes('.')) {
    return ALLOWED_SKILL_EXTENSIONLESS_NAMES.has(base);
  }
  return ALLOWED_SKILL_FILE_EXTENSIONS.has(getSkillFileExtension(base));
}

export function isScriptSkillExtension(relPath: string): boolean {
  return SCRIPT_EXTENSIONS.has(getSkillFileExtension(relPath));
}

/**
 * Validate a companion file path against all cross-OS, allowlist, and collision rules.
 * Returns a plain-English error message matching the design, or null when valid.
 */
export function validateCompanionFilePath(
  rawPath: string,
  existingPaths: Iterable<string>,
  ignorePath?: string
): string | null {
  const trimmed = rawPath.trim();
  if (!trimmed) return 'Give the file a name.';
  if (
    trimmed.startsWith('/') ||
    trimmed.endsWith('/') ||
    trimmed.includes('\\') ||
    trimmed.includes('\x00')
  ) {
    return 'Names can\'t contain < > : " | ? * or start/end with a slash.';
  }
  const segments = trimmed.split('/');
  if (segments.some((s) => s === '' || s === '.' || s === '..')) {
    return 'Invalid folder path.';
  }
  if (trimmed.length > MAX_SKILL_FILE_PATH_CHARS) {
    return `File path must be at most ${MAX_SKILL_FILE_PATH_CHARS} characters.`;
  }
  if (segments.some((s) => utf8ByteLength(s) > MAX_SKILL_FILE_SEGMENT_BYTES)) {
    return `Each folder or file name must be at most ${MAX_SKILL_FILE_SEGMENT_BYTES} bytes.`;
  }
  if (trimmed.toLowerCase() === 'skill.md') {
    return 'SKILL.md is the main file. Choose another name.';
  }
  if (isHiddenSkillPath(trimmed)) {
    return "Names can't start with a dot (.github, .env).";
  }
  for (const seg of segments) {
    if (seg.endsWith('.') || seg.endsWith(' ') || OS_INVALID_CHARS_RE.test(seg)) {
      return 'Names can\'t contain < > : " | ? * or end with a dot or space.';
    }
    const stem = seg.split('.', 1)[0].toUpperCase();
    if (WINDOWS_RESERVED_NAMES.has(stem)) {
      return `"${seg}" is reserved on Windows. Choose another name.`;
    }
  }
  if (!isAllowedSkillFilePath(trimmed)) {
    const baseMsg = 'Skills can only hold text files, such as .md, .txt, .json, .yaml or .csv.';
    return isScriptSkillExtension(trimmed) ? `${baseMsg} Scripts can't be added yet.` : baseMsg;
  }

  const candidateKey = skillPathCollisionKey(trimmed);
  const candidateParts = trimmed.split('/');
  const ignoreKey = ignorePath ? skillPathCollisionKey(ignorePath) : null;

  for (const existing of existingPaths) {
    const existingKey = skillPathCollisionKey(existing);
    if (ignoreKey !== null && existingKey === ignoreKey) continue;
    if (existingKey === candidateKey) {
      return `There's already a file called ${existing}. Names can't differ only in capitals.`;
    }
    if (existingKey.startsWith(`${candidateKey}/`)) {
      return `"${trimmed}" is already a folder, so it can't also be a file.`;
    }
    for (let depth = 1; depth < candidateParts.length; depth++) {
      const prefix = candidateParts.slice(0, depth).join('/');
      if (skillPathCollisionKey(prefix) === existingKey) {
        return `"${prefix}" is already a file, so it can't also be a folder.`;
      }
    }
  }
  return null;
}

export function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function skillBundleTotalBytes(content: string, files: Record<string, string>): number {
  let total = utf8ByteLength(content);
  for (const text of Object.values(files)) {
    total += utf8ByteLength(text);
  }
  return total;
}
