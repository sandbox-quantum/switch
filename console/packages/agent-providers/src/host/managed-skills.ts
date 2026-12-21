import { createHash } from 'node:crypto';
import { realpathSync } from 'node:fs';
import { chmod, lstat, mkdir, readdir, realpath, rm } from 'node:fs/promises';
import { dirname, isAbsolute, join, parse, posix, relative, sep } from 'node:path';
import { Document, isMap, parseDocument } from 'yaml';
import { z } from 'zod';
import { dirMode, fileMode } from './host-permissions';
import { removeTree, writeFileReplacing } from './replace-file';

export const SKILL_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
export const RESERVED_SKILL_NAMES = new Set(['switch']);
export const EXECUTABLE_SKILL_EXTENSIONS = new Set(['.sh', '.py', '.js', '.ps1']);

/** Return true when `relPath` is a runnable script that should be written executable on disk. */
export function isExecutableSkillFile(relPath: string): boolean {
  const base = posix.basename(relPath);
  const dot = base.lastIndexOf('.');
  if (dot <= 0) return false;
  return EXECUTABLE_SKILL_EXTENSIONS.has(base.slice(dot).toLowerCase());
}

export const managedSkillSchema = z.strictObject({
  name: z.string().regex(SKILL_NAME_RE),
  content: z.string(),
  /** Optional extra files relative to the skill folder (e.g. `templates/checklist.md`). */
  files: z
    .record(z.string(), z.string())
    .nullish()
    .transform((v) => (v && Object.keys(v).length > 0 ? v : undefined))
    .optional(),
});

export interface ManagedSkill {
  name: string;
  content: string;
  /** Optional extra files relative to the skill folder (e.g. `templates/checklist.md`). */
  files?: Record<string, string> | undefined;
  /** A connection's skill (`connectionSkill`), which the same-name rule leaves alone. */
  fromConnection?: true;
}

/**
 * A connection's skill as the session gets it: named `switch-<service>`, in
 * its folder and its frontmatter, so no skill of the person's or the
 * repository's, nor one attached to the agent under the service's name, can
 * take its place (`applySkillPrecedence` writes it whatever else has the
 * name). A service name too long for the prefix is shortened, with a hash of
 * the whole name so two such services still get different names.
 */
export function connectionSkill(skill: ManagedSkill): ManagedSkill {
  let name = `switch-${skill.name}`;
  if (name.length > 64) {
    const hash = createHash('sha256').update(skill.name).digest('hex').slice(0, 8);
    name = `switch-${skill.name.slice(0, 64 - 'switch-'.length - hash.length - 1)}-${hash}`;
  }
  // A service name is a slug, which the prefix (shortened above) keeps one.
  if (!SKILL_NAME_RE.test(name)) throw new Error(`Not a skill name: ${name}`);
  return {
    ...skill,
    name,
    content: withSkillName(skill.content, name, skill.name),
    fromConnection: true,
  };
}

/** A SKILL.md's frontmatter block (after any byte-order mark), empty or not, and its text. */
const FRONTMATTER = /^\uFEFF?---\r?\n(?:([\s\S]*?)\r?\n)?---[ \t]*(?:\r?\n|$)/;

/**
 * `content` with its frontmatter `name` set to `name`, the rest of it kept as
 * it was (no line is wrapped). Frontmatter that is missing, empty or not
 * YAML a skill can have is replaced with one naming the skill, so its name
 * always matches its folder, and describing it: with its own description
 * where that line can still be read, else one made from `service`, so the
 * skill is still listed by what it is for.
 */
function withSkillName(content: string, name: string, service: string): string {
  // Written with the line endings the file has (a checkout on Windows may
  // have turned them into CRLF).
  const eol = content.includes('\r\n') ? '\r\n' : '\n';
  const match = content.match(FRONTMATTER);
  const body = match ? content.slice(match[0].length) : `${eol}${content.replace(/^\uFEFF/, '')}`;
  const frontmatter = match ? parseDocument(match[1] ?? '') : null;
  const usable = frontmatter && !frontmatter.errors.length && isMap(frontmatter.contents);
  const document = usable
    ? frontmatter
    : new Document({
        name,
        description:
          (match && descriptionLine(match[1] ?? '')) ||
          `How to use the ${service} connection granted to this agent. Read before acting on ${service}.`,
      });
  document.set('name', name);
  const yaml = document.toString({ lineWidth: 0 }).trimEnd().replace(/\r?\n/g, eol);
  return `---${eol}${yaml}${eol}---${eol}${body}`;
}

/** The `description:` line of frontmatter that isn't YAML as a whole, read on its own; '' when there is none. */
function descriptionLine(frontmatter: string): string {
  const line = frontmatter.split(/\r?\n/).find((text) => text.startsWith('description:'));
  if (!line) return '';
  const document = parseDocument(line);
  const description: unknown = document.errors.length ? undefined : document.get('description');
  return typeof description === 'string' ? description.trim() : '';
}

/**
 * The skills one session gets: the agent's own (its template's and the ones
 * attached to it), then the skills of its service grants (GitHub's, say),
 * each under a name of Switch's own (`connectionSkill`), so attaching a skill
 * named after a service never takes the connection's away. An attached skill
 * that has that very name gives way to the connection's, and `onClash` is
 * told the name (never the content).
 */
export function sessionSkills(
  agentSkills: readonly ManagedSkill[],
  serviceSkills: readonly ManagedSkill[],
  onClash: (name: string) => void = (name) =>
    console.warn(
      `The agent has its own skill named ${JSON.stringify(name)}, which a connection's skill is named, so the agent's is left out.`
    )
): ManagedSkill[] {
  const granted = serviceSkills.map(connectionSkill);
  const names = new Set(granted.map((skill) => skill.name));
  const own = agentSkills.filter((skill) => {
    if (!names.has(skill.name)) return true;
    onClash(skill.name);
    return false;
  });
  return [...own, ...granted];
}

/** Reject empty, absolute, backslash, parent-traversing, trailing-slash, colon, or `SKILL.md`-colliding paths. */
export function isSafeSkillFilePath(relPath: string): boolean {
  if (
    !relPath ||
    relPath.startsWith('/') ||
    relPath.endsWith('/') ||
    relPath.includes('\\') ||
    relPath.includes('\0') ||
    relPath.includes(':') ||
    /[<>:"|?*\p{Cc}\p{Cf}\u007f\u00a0\u2028\u2029\u3164]/u.test(relPath) ||
    isAbsolute(relPath)
  ) {
    return false;
  }
  const segments = relPath.split('/');
  if (
    segments.some(
      (seg) =>
        !seg ||
        seg === '.' ||
        seg === '..' ||
        seg.endsWith('.') ||
        seg.endsWith(' ') ||
        /^(?:con|prn|aux|nul|com[1-9\u00b9\u00b2\u00b3]|lpt[1-9\u00b9\u00b2\u00b3])(?:\..*)?$/i.test(
          seg
        )
    )
  ) {
    return false;
  }
  const normalized = posix.normalize(relPath);
  if (
    !normalized ||
    normalized === '.' ||
    normalized === '..' ||
    normalized.startsWith('../') ||
    normalized.startsWith('/') ||
    normalized.toLowerCase() === 'skill.md' ||
    normalized.split('/')[0]?.toLowerCase() === 'skill.md'
  ) {
    return false;
  }
  return true;
}

/**
 * Makes `parts` folders below `dir`, one level at a time, taking one that
 * exists only when it is a real folder: a link in the way is refused.
 */
async function realFoldersUnder(dir: string, parts: readonly string[]): Promise<void> {
  let path = dir;
  for (const part of parts) {
    path = join(path, part);
    try {
      await mkdir(path);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error;
      const found = await lstat(path);
      if (!found.isDirectory() || found.isSymbolicLink())
        throw new Error(
          `A skill folder ${path} is not a real folder, so nothing was written to it.`
        );
    }
  }
}

/** Write one skill (`SKILL.md` plus any validated companion files) into `dir`. */
export async function writeSkillBundle(dir: string, skill: ManagedSkill): Promise<void> {
  // Made fresh, one level at a time (its parent exists): a link put back at
  // the path since it was removed is refused, never written through.
  await mkdir(dir);
  // Read-only, so an agent whose workspace includes the folder (Antigravity's
  // `--add-dir`) can't edit Switch's skill files in place without asking. The
  // folders stay writable, for Switch's own rewrite and cleanup.
  await writeFileReplacing(join(dir, 'SKILL.md'), skill.content, fileMode(0o444));
  if (!skill.files) return;
  for (const [relPath, content] of Object.entries(skill.files)) {
    if (!isSafeSkillFilePath(relPath)) continue;
    const normalized = posix.normalize(relPath);
    const target = join(dir, ...normalized.split('/'));
    await realFoldersUnder(dir, normalized.split('/').slice(0, -1));
    await writeFileReplacing(target, content, fileMode(0o444));
    if (process.platform !== 'win32' && isExecutableSkillFile(normalized)) {
      await chmod(target, fileMode(0o500));
    }
  }
}

/**
 * `root` joined with `parts`, every part below `root` made a real directory:
 * whatever else is in the way (a symbolic link, which is removed and never
 * followed, or a file) is replaced with one. Only the session root itself is
 * trusted, so a link planted anywhere below it cannot have Switch prune, write
 * or let the agent read somewhere else. Returns the folder's real path, after
 * checking it is the one under the root's real path.
 */
export async function realDirectoryUnder(root: string, parts: readonly string[]): Promise<string> {
  let path = root;
  for (const part of parts) {
    path = join(path, part);
    const found = await lstat(path).catch(() => null);
    if (found?.isDirectory()) continue;
    if (found) await rm(path, { force: true });
    await mkdir(path, { mode: dirMode(0o700) });
  }
  await chmod(path, dirMode(0o700));
  const expected = join(await realpath(root), ...parts);
  if ((await realpath(path)) !== expected)
    throw new Error(
      `Switch's skills folder ${path} is not where it should be, so nothing was written to it.`
    );
  return expected;
}

/**
 * Remove `root` joined with `parts`, unless a part above it is not a real
 * directory: then nothing of the session's is there, and a link is never
 * followed to remove what it points at.
 */
async function removeUnder(root: string, parts: readonly string[]): Promise<void> {
  let path = root;
  for (const part of parts.slice(0, -1)) {
    path = join(path, part);
    if (!(await lstat(path).catch(() => null))?.isDirectory()) return;
  }
  await removeTree(join(path, parts.at(-1)!));
}

/**
 * Sync a set of skills into `skillsRoot/<name>/...` (a real directory, from
 * `realDirectoryUnder`), pruning any stale entries from previous runs.
 * Returns the list of materialized skill directories.
 */
async function syncSkillsDir(
  skillsRoot: string,
  skills: readonly ManagedSkill[]
): Promise<Array<{ skill: ManagedSkill; dir: string }>> {
  const existing = await readdir(skillsRoot, { withFileTypes: true });
  const wanted = new Set<string>();
  const written: Array<{ skill: ManagedSkill; dir: string }> = [];
  for (const skill of skills) {
    if (!SKILL_NAME_RE.test(skill.name) || RESERVED_SKILL_NAMES.has(skill.name)) continue;
    wanted.add(skill.name);
    const dir = join(skillsRoot, skill.name);
    await removeTree(dir);
    await writeSkillBundle(dir, skill);
    written.push({ skill, dir });
  }
  for (const entry of existing) {
    if (!wanted.has(entry.name)) {
      await removeTree(join(skillsRoot, entry.name));
    }
  }
  return written;
}

function claudeSkillsPluginParts(sessionId: string): string[] {
  const key = createHash('sha256').update(sessionId).digest('hex');
  return ['provider-home', 'claude-skills-plugin', key];
}

/** Remove the session-only local Claude Code plugin directory when the session ends. */
export async function removeClaudeSkillsPlugin(root: string, sessionId: string): Promise<void> {
  await removeUnder(root, claudeSkillsPluginParts(sessionId));
}

/**
 * Prepare a session-only local Claude Code plugin directory under `root`
 * holding the session's Switch skills. Passed to Claude Code via
 * `options.plugins: [{ type: 'local', path }]` so skills are visible only to
 * this Switch session and never touch `~/.claude` or the user's repo.
 */
export async function prepareClaudeSkillsPlugin(
  root: string,
  sessionId: string,
  skills: readonly ManagedSkill[]
): Promise<string | null> {
  const parts = claudeSkillsPluginParts(sessionId);
  const filtered = skills.filter(
    (s) => SKILL_NAME_RE.test(s.name) && !RESERVED_SKILL_NAMES.has(s.name)
  );
  if (filtered.length === 0) {
    await removeUnder(root, parts);
    return null;
  }
  const pluginDir = await realDirectoryUnder(root, parts);
  const manifestDir = await realDirectoryUnder(root, [...parts, '.claude-plugin']);
  await writeFileReplacing(
    join(manifestDir, 'plugin.json'),
    JSON.stringify(
      {
        name: 'switch-skills',
        description: 'Skills delivered by Switch for this session.',
      },
      null,
      2
    ),
    fileMode(0o644)
  );
  await syncSkillsDir(await realDirectoryUnder(root, [...parts, 'skills']), filtered);
  return pluginDir;
}

const SESSION_SKILLS_PARTS = ['provider-home', 'switch-skills'];
const SESSION_FILES_PARTS = ['provider-home', 'switch-files'];

/**
 * The folder for files a provider's launch writes to point its CLI at the
 * session skills folder (Qwen Code's copy of the machine's defaults, DeepSeek
 * Harness's overlay): beside that folder, not in it, since the agent may read
 * the skills folder without asking and it holds skills only. Removed with it
 * (`removeSessionSkillsDir`). `skillsDir` is the one Switch gave, with no
 * `skillsDirLayout`.
 */
export async function sessionFilesDir(skillsDir: string): Promise<string> {
  return realDirectoryUnder(dirname(dirname(skillsDir)), SESSION_FILES_PARTS);
}

/**
 * For providers with no session-only skills folder of their own (ACP
 * providers, Pi): write the session's skills to `<root>/provider-home/switch-skills`,
 * outside the agent's working directory and the person's own skill folders,
 * so the agent can read them with its file tools and run their scripts.
 * Returns the folder's real path and each skill's directory, or null when
 * there are none.
 */
export async function prepareSessionSkillsDir(
  root: string,
  skills: readonly ManagedSkill[],
  layout: readonly string[] = []
): Promise<{ dir: string; written: Array<{ skill: ManagedSkill; dir: string }> } | null> {
  // A layout another session used is replaced: only this one's folders stay.
  await removeUnder(root, SESSION_SKILLS_PARTS);
  const dir = await realDirectoryUnder(root, [...SESSION_SKILLS_PARTS, ...layout]);
  const written = await syncSkillsDir(dir, skills);
  if (written.length > 0) return { dir, written };
  await removeUnder(root, SESSION_SKILLS_PARTS);
  return null;
}

/** Remove the session's skills folder, and the files beside it that point at it, when the session ends. */
export async function removeSessionSkillsDir(root: string): Promise<void> {
  await removeUnder(root, SESSION_SKILLS_PARTS);
  await removeUnder(root, SESSION_FILES_PARTS);
}

/**
 * The skills folder an adapter lets the agent read without asking: the one
 * `prepareSessionSkillsDir` gave, only while nothing along it is a link, as
 * its real path (`realpathSync.native`, as `pathScope` checks the agent's paths), or
 * null. On Windows a path can also differ from its real one by spelling
 * alone (`RUNNER~1` for `runneradmin`), so there each part is looked at.
 */
export async function noAskSkillsDir(dir: string | undefined): Promise<string | null> {
  if (!dir || !isAbsolute(dir)) return null;
  // Resolved as `pathScope` resolves the agent's paths, so both are in one form.
  let real: string;
  try {
    real = realpathSync.native(dir);
  } catch {
    return null;
  }
  if (real === dir) return dir;
  if (process.platform !== 'win32') return null;
  const { root } = parse(dir);
  let current = root;
  for (const part of relative(root, dir).split(sep).filter(Boolean)) {
    current = join(current, part);
    const found = await lstat(current).catch(() => null);
    if (!found?.isDirectory() || found.isSymbolicLink()) return null;
  }
  return real;
}

/**
 * The `description` in a SKILL.md's YAML frontmatter, whitespace folded to
 * single spaces, or '' when it has none.
 */
export function parseSkillDescription(content: string): string {
  const match = content.match(FRONTMATTER);
  if (!match) return '';
  const frontmatter = parseDocument(match[1] ?? '');
  if (frontmatter.errors.length || !isMap(frontmatter.contents)) return '';
  const description: unknown = frontmatter.get('description');
  return typeof description === 'string' ? description.replace(/\s+/g, ' ').trim() : '';
}

/**
 * The index of a session's skills for providers that have no skills of their
 * own (ACP providers, Pi), put in `systemContext`: each skill's name,
 * description and where its SKILL.md is on disk (`prepareSessionSkillsDir`).
 * The agent reads a skill with its file tools only when the task calls for it,
 * or, for the skills attached to the agent, with `read_skill` on the `switch`
 * MCP server.
 */
export function buildFallbackSkillsContext(
  written: readonly { skill: ManagedSkill; dir: string }[]
): string | null {
  if (written.length === 0) return null;
  const bullets = written.map(({ skill, dir }) => {
    const desc = parseSkillDescription(skill.content);
    return `- **${skill.name}**${desc ? ` — ${desc}` : ''} (\`${join(dir, 'SKILL.md')}\`)`;
  });
  return [
    '## Available Switch skills (read on demand)',
    '',
    'These skills are delivered by Switch for this session. When a task calls for one, open its SKILL.md with your file-read tool, not a shell command; paths in it are relative to its folder, and the scripts beside it are runnable. The `read_skill` tool on the `switch` MCP server also reads the skills attached to this agent.',
    ...bullets,
  ].join('\n');
}
