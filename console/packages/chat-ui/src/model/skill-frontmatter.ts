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

// Plain YAML scalars the server's YAML 1.1 safe loader reads as something
// other than text (PyYAML's implicit resolvers), so a `name: 2048` header has
// no name as far as the server is concerned.
const YAML_NON_STRING_PLAIN = [
  /^(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$/,
  /^(?:~|null|Null|NULL)$/,
  /^(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$/,
  /^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$/,
  /^(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[Tt]|[ \t]+)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?(?:[ \t]*(?:Z|[-+][0-9]{1,2}(?::[0-9]{2})?))?)$/,
  /^(?:<<|=)$/,
];

const HEADER_KEY_LINE_RE = /^(?:"([^"\\]*)"|'([^']*)'|([^\s:#"'][^:#]*?))[ \t]*:(?:[ \t]+(.*)|)$/;

/** The text a header value holds as far as YAML is concerned, or null when it
 * isn't text (a number, a boolean, a date, a list, null, an alias…) or can't
 * be read. `rest` is what follows the colon; `more` the indented lines below. */
function headerTextValue(rest: string, more: string[]): string | null {
  const v = rest.trim();
  if (v.startsWith('"')) {
    const m = /^"((?:[^"\\]|\\.)*)"[ \t]*(?:#.*)?$/.exec(v);
    return m ? unquoteYamlScalar(`"${m[1]}"`) : null;
  }
  if (v.startsWith("'")) {
    const m = /^'((?:[^']|'')*)'[ \t]*(?:#.*)?$/.exec(v);
    return m ? m[1]!.replace(/''/g, "'") : null;
  }
  if (/^[|>][-+0-9]*[ \t]*(?:#.*)?$/.test(v)) {
    return more.map((l) => l.trim()).join('\n');
  }
  const plain = [v.replace(/(?:^|[ \t]+)#.*$/, ''), ...more.map((l) => l.trim())]
    .filter(Boolean)
    .join(' ')
    .trim();
  if (!plain) return null;
  if (/^[[{&*!|>@`%#]/.test(plain) || /^[-?](?:[ \t]|$)/.test(plain)) return null;
  if (/:(?:[ \t]|$)/.test(plain)) return null;
  if (YAML_NON_STRING_PLAIN.some((re) => re.test(plain))) return null;
  return plain;
}

/** The `name` and `description` a header holds as text, the way the
 * server's YAML reads them (null when missing or not text), or null when
 * there's no header or the server would refuse it whole. */
export function readSkillHeaderText(
  content: string
): { name: string | null; description: string | null } | null {
  const match = FRONTMATTER_RE.exec(content.replace(/^\uFEFF/, ''));
  if (!match) return null;
  const lines = (match[2] ?? '').split(/\r?\n/);
  const values = new Map<string, string | null>();
  const seen = new Set<string>();
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;
    if (!line.trim() || /^[ \t]/.test(line) || line.trimStart().startsWith('#')) continue;
    const m = HEADER_KEY_LINE_RE.exec(line);
    if (!m) continue;
    const key = (m[1] ?? m[2] ?? m[3] ?? '').trim();
    // The server refuses a header with a key twice, so it has no name at all.
    if (seen.has(key)) return null;
    seen.add(key);
    if (key !== 'name' && key !== 'description') continue;
    const more: string[] = [];
    for (let j = i + 1; j < lines.length && (/^[ \t]/.test(lines[j]!) || !lines[j]!.trim()); j++) {
      more.push(lines[j]!);
    }
    values.set(key, headerTextValue(m[4] ?? '', more));
  }
  const text = (key: string) => values.get(key)?.trim() || null;
  return { name: text('name'), description: text('description') };
}

/** True when a lone `.md` file has the header a skill needs: `name` and
 * `description` that are non-empty text as the server's YAML reads them. The
 * server stays the authority on the header's details; this only spots files
 * it would import with no name of their own. */
export function hasSkillHeader(content: string): boolean {
  const header = readSkillHeaderText(content);
  return Boolean(header?.name && header.description);
}

/** The name the server gives an upload whose SKILL.md has no name and that
 * came with no folder name: a lone .md is sent that way, so its file name
 * can never become the skill's name. */
export const SKILL_FALLBACK_SLUG = 'imported-skill';

/** True when the server's preview of a lone .md fell back to
 * {@link SKILL_FALLBACK_SLUG}, i.e. it found no name in the header, unless
 * the header really is called that. */
export function isFallbackSkillName(previewSlug: string, content: string): boolean {
  if (previewSlug !== SKILL_FALLBACK_SLUG) return false;
  const name = readSkillHeaderText(content)?.name;
  return !name || slugifySkillTitle(name) !== SKILL_FALLBACK_SLUG;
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
