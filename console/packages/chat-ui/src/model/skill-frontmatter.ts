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
  const dashed = input
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9_-]+/g, '-');
  // Trim dashes with a loop: `/-+$/` retries from every dash in a long run.
  let start = 0;
  let end = dashed.length;
  while (start < end && dashed[start] === '-') start++;
  while (end > start && dashed[end - 1] === '-') end--;
  return dashed.slice(start, end).slice(0, 64);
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

/** YAML's double-quoted escapes, each as the character it stands for. */
const DOUBLE_QUOTED_ESCAPES: Record<string, string> = {
  '0': '\0',
  a: '\x07',
  b: '\b',
  t: '\t',
  '\t': '\t',
  n: '\n',
  v: '\v',
  f: '\f',
  r: '\r',
  e: '\x1b',
  ' ': ' ',
  '"': '"',
  '/': '/',
  '\\': '\\',
  N: '\x85',
  _: '\xa0',
  L: '\u2028',
  P: '\u2029',
};

/**
 * The text of a double-quoted YAML scalar, with every escape YAML defines read
 * back: the server writes a duplicated skill's name and description this way
 * (`\xNN`, `\uNNNN`, `\_`, …), and an edit of the SKILL.md text must keep them.
 */
function unescapeDoubleQuoted(inner: string): string {
  return inner.replace(
    /\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[\s\S])/g,
    (match, esc: string) => {
      if (esc.length > 1) {
        const code = parseInt(esc.slice(1), 16);
        // Past the last code point it isn't a character: leave it as written.
        return code <= 0x10ffff ? String.fromCodePoint(code) : match;
      }
      return DOUBLE_QUOTED_ESCAPES[esc] ?? match;
    }
  );
}

function unquoteYamlScalar(raw: string): string {
  const s = raw.trim();
  if (
    (s.startsWith('"') && s.endsWith('"') && s.length >= 2) ||
    (s.startsWith("'") && s.endsWith("'") && s.length >= 2)
  ) {
    const inner = s.slice(1, -1);
    return s.startsWith('"') ? unescapeDoubleQuoted(inner) : inner.replace(/''/g, "'");
  }
  return s;
}

/** Characters YAML won't print as they are in a scalar: C0 and C1 controls,
 * DEL, NEL, the line and paragraph separators, the byte-order mark, U+FFFE/F. */
const UNPRINTABLE = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u2028\u2029\ufeff\ufffe\uffff]/;

const ESCAPE_AS: Record<string, string> = {
  '\\': '\\\\',
  '"': '\\"',
  '\0': '\\0',
  '\x07': '\\a',
  '\b': '\\b',
  '\t': '\\t',
  '\n': '\\n',
  '\v': '\\v',
  '\f': '\\f',
  '\r': '\\r',
  '\x1b': '\\e',
  '\x85': '\\N',
  '\u2028': '\\L',
  '\u2029': '\\P',
};

/** `value` as a YAML double-quoted scalar, every unprintable character
 * escaped, as the server writes one (core `_yaml_double_quoted`). */
function escapeDoubleQuoted(value: string): string {
  let out = '';
  for (const ch of value) {
    const code = ch.codePointAt(0) ?? 0;
    if (ESCAPE_AS[ch]) out += ESCAPE_AS[ch];
    else if (code >= 0xd800 && code <= 0xdfff) out += '\\uFFFD';
    else if (UNPRINTABLE.test(ch)) {
      out +=
        code > 0xff
          ? `\\u${code.toString(16).toUpperCase().padStart(4, '0')}`
          : `\\x${code.toString(16).toUpperCase().padStart(2, '0')}`;
    } else out += ch;
  }
  return `"${out}"`;
}

function formatYamlScalar(value: string): string {
  if (!value) return '""';
  const needsQuote =
    /[\r\n]/.test(value) ||
    UNPRINTABLE.test(value) ||
    /[\ud800-\udfff]/.test(value) ||
    /^[-?:,[\]{}#&*!|>'"%@`]/.test(value) ||
    value.includes(': ') ||
    value.includes(':\t') ||
    value.includes(' #') ||
    value.endsWith(':') ||
    value !== value.trim() ||
    /^(true|false|null|yes|no|on|off|y|n|~)$/i.test(value) ||
    /^[+-]?(?:0x[0-9a-f]+|0o[0-7]+|\d+(?:\.\d+)?(?:e[+-]?\d+)?|\.inf|\.nan)$/i.test(value) ||
    /^\d{4}-\d{2}-\d{2}(?:[tT ].*)?$/.test(value) ||
    YAML_NON_STRING_PLAIN.some((re) => re.test(value));
  return needsQuote ? escapeDoubleQuoted(value) : value;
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

const isBlank = (ch: string | undefined) => ch === ' ' || ch === '\t';

/** Split a top-level header line into its key and what follows the colon,
 * or null when it isn't a `key: value` line. No regex: header lines come from
 * files people drop, and a backtracking pattern can take seconds on one. */
function splitHeaderKeyLine(line: string): { key: string; rest: string } | null {
  let keyEnd: number;
  let key: string;
  const q = line[0];
  if (q === '"' || q === "'") {
    const close = line.indexOf(q, 1);
    if (close < 0) return null;
    key = line.slice(1, close);
    keyEnd = close + 1;
    while (isBlank(line[keyEnd])) keyEnd++;
    if (line[keyEnd] !== ':') return null;
  } else {
    // The first colon followed by a blank or the end of the line.
    keyEnd = -1;
    for (let i = line.indexOf(':'); i >= 0; i = line.indexOf(':', i + 1)) {
      if (i + 1 === line.length || isBlank(line[i + 1])) {
        keyEnd = i;
        break;
      }
    }
    if (keyEnd <= 0) return null;
    key = line.slice(0, keyEnd).trimEnd();
    if (!key || key.startsWith('#')) return null;
  }
  return { key, rest: line.slice(keyEnd + 1) };
}

/** `value` without a trailing ` # comment` (a `#` at the start or after a
 * blank starts one). */
function stripYamlComment(value: string): string {
  for (let i = value.indexOf('#'); i >= 0; i = value.indexOf('#', i + 1)) {
    if (i === 0 || isBlank(value[i - 1])) return value.slice(0, i);
  }
  return value;
}

/** Where a quoted scalar opened at `from` (on `line[from - 1]`) closes, or -1
 * when it runs past the end of the line. */
function quoteCloseIndex(line: string, quote: string, from: number): number {
  for (let i = from; i < line.length; i++) {
    if (quote === '"' && line[i] === '\\') {
      i++;
    } else if (line[i] === quote) {
      if (quote === "'" && line[i + 1] === "'") i++;
      else return i;
    }
  }
  return -1;
}

// Tags that make a value something other than text.
const NON_TEXT_TAG_RE =
  /^!!(?:null|bool|int|float|timestamp|binary|seq|map|omap|pairs|set)(?:[ \t]|$)/;

/** The text a header value holds as far as YAML is concerned, or null when
 * it is clearly missing or clearly not text (a number, a boolean, a date, a
 * list, null, an alias…). What this doesn't model (a tag, a quoted value
 * wrapped over lines) counts as present: the server decides, and the
 * fallback-name and no-description checks on its preview catch the rest.
 * `rest` is what follows the colon; `more` the indented lines below it. */
function headerTextValue(rest: string, more: string[]): string | null {
  const v = rest.trim();
  const moreText = more
    .map((l) => l.trim())
    .filter(Boolean)
    .join(' ');
  const q = v[0];
  if (q === '"' || q === "'") {
    const m =
      q === '"'
        ? /^"((?:[^"\\]|\\.)*)"[ \t]*(?:#.*)?$/.exec(v)
        : /^'((?:[^']|'')*)'[ \t]*(?:#.*)?$/.exec(v);
    if (m) {
      return q === '"' ? unquoteYamlScalar(`"${m[1]}"`) : m[1]!.replace(/''/g, "'");
    }
    // A quoted value wrapped over lines: present unless it holds nothing.
    const inner = `${v.slice(1)} ${moreText}`.replace(/["'\s]/g, '');
    return inner ? `${v.slice(1)} ${moreText}`.trim() : null;
  }
  if (q === '|' || q === '>') {
    return more.map((l) => l.trim()).join('\n');
  }
  if (q === '!') {
    return NON_TEXT_TAG_RE.test(v) ? null : `${v} ${moreText}`.trim();
  }
  const plain = [stripYamlComment(v).trim(), moreText].filter(Boolean).join(' ').trim();
  if (!plain) return null;
  if (/^[[{&*|>@`%#]/.test(plain) || /^[-?](?:[ \t]|$)/.test(plain)) return null;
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
  // YAML also breaks lines at NEL, LS and PS.
  const lines = (match[2] ?? '').split(/\r\n|[\n\r\u0085\u2028\u2029]/);
  const values = new Map<string, string | null>();
  const seen = new Set<string>();
  // The quote a value opened and didn't close on its line: lines up to the
  // closing quote belong to that value, even when they look like keys.
  let openQuote: string | null = null;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;
    if (openQuote) {
      if (quoteCloseIndex(line, openQuote, 0) >= 0) openQuote = null;
      continue;
    }
    if (!line.trim() || /^[ \t]/.test(line) || line.trimStart().startsWith('#')) continue;
    const kv = splitHeaderKeyLine(line);
    if (!kv) continue;
    const key = kv.key.trim();
    const value = kv.rest.trim();
    if ((value[0] === '"' || value[0] === "'") && quoteCloseIndex(value, value[0], 1) < 0) {
      openQuote = value[0];
    }
    // The server refuses a header with a key twice, so it has no name at all.
    if (seen.has(key)) return null;
    seen.add(key);
    if (key !== 'name' && key !== 'description') continue;
    const more: string[] = [];
    for (let j = i + 1; j < lines.length && (/^[ \t]/.test(lines[j]!) || !lines[j]!.trim()); j++) {
      more.push(lines[j]!);
    }
    values.set(key, headerTextValue(kv.rest, more));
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

export const SKILL_NAME_NEEDS_ALNUM_MESSAGE =
  "This skill's name needs at least one letter or number.";

/** Why a lone `.md` can't be imported as a skill, as the sentence to show,
 * or null when its header looks fine. A name with no ASCII letter or digit
 * (`技能`, an emoji, `!!!`) leaves the server nothing to make a short name
 * from, so it is refused with its own message. */
export function skillHeaderProblem(content: string): string | null {
  const header = readSkillHeaderText(content);
  if (!header?.name || !header.description) return SKILL_HEADER_MISSING_MESSAGE;
  if (!/[A-Za-z0-9]/.test(header.name)) return SKILL_NAME_NEEDS_ALNUM_MESSAGE;
  return null;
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
