/**
 * Line-level YAML frontmatter helpers for Switch skills (hybrid A + B):
 * SKILL.md is the canonical document, while Short name (`name`) and
 * Description (`description`) stay two-way synced with form fields without
 * reordering other keys or stripping comments.
 */

export const SKILL_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
export const RESERVED_SKILL_NAMES = new Set(['switch']);
export const MAX_SKILL_DESCRIPTION_CHARS = 1024;

const FRONTMATTER_RE = /^---[ \t]*(\r?\n)(?:([\s\S]*?)(\r?\n))?---[ \t]*(?:\r?\n|$)/;
const KEY_LINE_RE = /^([A-Za-z0-9_-]+)\s*:(.*)$/;

export function slugifySkillTitle(input: string): string {
  return input
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 64);
}

export function validateSkillNameInput(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return 'Short name is required.';
  if (trimmed.length > 64) return 'Short name must be at most 64 characters.';
  if (!SKILL_NAME_RE.test(trimmed)) {
    return 'Use lowercase letters, digits, hyphens, or underscores (starting with a letter or digit).';
  }
  if (RESERVED_SKILL_NAMES.has(trimmed)) {
    return `'${trimmed}' is reserved by Switch.`;
  }
  return null;
}

export function validateSkillDescriptionInput(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return 'Description is required so agents know when to use this skill.';
  if (trimmed.length > MAX_SKILL_DESCRIPTION_CHARS) {
    return `Description must be at most ${MAX_SKILL_DESCRIPTION_CHARS} characters.`;
  }
  return null;
}

function unquoteYamlScalar(raw: string): string {
  const s = raw.trim();
  if (
    (s.startsWith('"') && s.endsWith('"') && s.length >= 2) ||
    (s.startsWith("'") && s.endsWith("'") && s.length >= 2)
  ) {
    const inner = s.slice(1, -1);
    return s.startsWith('"')
      ? inner.replace(/\\([\\"nrt])/g, (_m, ch: string) => {
          switch (ch) {
            case 'n':
              return '\n';
            case 'r':
              return '\r';
            case 't':
              return '\t';
            case '"':
              return '"';
            case '\\':
              return '\\';
            default:
              return ch;
          }
        })
      : inner.replace(/''/g, "'");
  }
  return s;
}

function formatYamlScalar(value: string): string {
  if (!value) return '""';
  const needsQuote =
    /[\r\n]/.test(value) ||
    /^[-?:,[\]{}#&*!|>'"%@`]/.test(value) ||
    value.includes(': ') ||
    value.includes(' #') ||
    value.endsWith(':') ||
    value !== value.trim() ||
    /^(true|false|null|yes|no|on|off|y|n|~)$/i.test(value) ||
    /^[+-]?(?:0x[0-9a-f]+|0o[0-7]+|\d+(?:\.\d+)?(?:e[+-]?\d+)?|\.inf|\.nan)$/i.test(value) ||
    /^\d{4}-\d{2}-\d{2}(?:[tT ].*)?$/.test(value);
  if (needsQuote) {
    const escaped = value
      .replace(/\\/g, '\\\\')
      .replace(/"/g, '\\"')
      .replace(/\n/g, '\\n')
      .replace(/\r/g, '\\r');
    return `"${escaped}"`;
  }
  return value;
}

export function parseSkillFrontmatter(content: string): {
  hasFrontmatter: boolean;
  name: string | null;
  description: string | null;
} {
  const match = FRONTMATTER_RE.exec(content);
  if (!match) return { hasFrontmatter: false, name: null, description: null };
  const rawHeader = match[2] ?? '';
  const lines = rawHeader ? rawHeader.split(/\r?\n/) : [];
  let name: string | null = null;
  let description: string | null = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;
    if (line.startsWith(' ') || line.startsWith('\t')) continue;
    const m = KEY_LINE_RE.exec(line);
    if (!m) continue;
    const key = m[1]!;
    if (key !== 'name' && key !== 'description') continue;
    const rest = m[2]!.trim();
    let val: string;
    if (rest && !/^[|>][-+]?$/.test(rest)) {
      val = unquoteYamlScalar(rest);
    } else {
      const collected: string[] = [];
      for (let j = i + 1; j < lines.length; j++) {
        const sub = lines[j]!;
        if (/^\s+/.test(sub)) {
          collected.push(sub.trim());
        } else if (sub.trim() === '') {
          continue;
        } else {
          break;
        }
      }
      val = collected.join(' ').trim();
    }
    if (key === 'name') name = val;
    if (key === 'description') description = val;
  }
  return { hasFrontmatter: true, name, description };
}

export function setFrontmatterKeyInPlace(
  content: string,
  key: 'name' | 'description',
  value: string
): string {
  const formatted = `${key}: ${formatYamlScalar(value)}`;
  const match = FRONTMATTER_RE.exec(content);
  if (!match) {
    const body = content.replace(/^\r?\n+/, '');
    return body ? `---\n${formatted}\n---\n\n${body}` : `---\n${formatted}\n---\n`;
  }
  const nl = match[1]!;
  const rawHeader = match[2] ?? '';
  const lines = rawHeader ? rawHeader.split(/\r?\n/) : [];
  const out: string[] = [];
  let found = false;
  let i = 0;
  while (i < lines.length) {
    const line = lines[i]!;
    const m = KEY_LINE_RE.exec(line);
    if (m && m[1] === key && !line.startsWith(' ') && !line.startsWith('\t')) {
      if (!found) {
        out.push(formatted);
        found = true;
      }
      i += 1;
      while (i < lines.length && (/^\s+/.test(lines[i]!) || lines[i]!.trim() === '')) {
        if (lines[i]!.trim() === '') {
          let j = i + 1;
          while (j < lines.length && lines[j]!.trim() === '') j += 1;
          if (j >= lines.length || !/^\s+/.test(lines[j]!)) break;
        }
        i += 1;
      }
      continue;
    }
    out.push(line);
    i += 1;
  }
  if (!found) {
    if (key === 'name') {
      out.unshift(formatted);
    } else {
      const nameIdx = out.findIndex((l) => /^name\s*:/.test(l));
      out.splice(nameIdx >= 0 ? nameIdx + 1 : 0, 0, formatted);
    }
  }
  const body = content.slice(match[0].length).replace(/^\r?\n+/, '');
  const header = out.join(nl);
  return body ? `---${nl}${header}${nl}---${nl}${nl}${body}` : `---${nl}${header}${nl}---${nl}`;
}

export const SKILL_HEADER_MISSING_MESSAGE =
  "This file doesn't have a skill header (name and description at the top). Are you sure it's a skill?";

/** True when a lone `.md` file has the header a skill needs: frontmatter with
 * a non-empty `name` and `description`. The server stays the authority on the
 * header's details; this only spots files that aren't skills at all. */
export function hasSkillHeader(content: string): boolean {
  const parsed = parseSkillFrontmatter(content.replace(/^\uFEFF/, ''));
  return Boolean(parsed.name?.trim() && parsed.description?.trim());
}

/** True when the server refused an imported SKILL.md because its header
 * doesn't parse (bad YAML, duplicate keys and the like). A lone .md refused
 * this way gets {@link SKILL_HEADER_MISSING_MESSAGE} rather than parser text;
 * other refusals, such as an over-long description, keep the server's words. */
export function isSkillHeaderRejection(errorCode: unknown, message: unknown): boolean {
  return (
    errorCode === 'invalid_skill_md' && typeof message === 'string' && /frontmatter/i.test(message)
  );
}
