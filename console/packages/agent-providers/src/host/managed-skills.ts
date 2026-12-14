import { createHash } from 'node:crypto';
import { chmod, lstat, mkdir, readdir, rm, writeFile } from 'node:fs/promises';
import { dirname, isAbsolute, join, posix } from 'node:path';
import { z } from 'zod';
import { dirMode, fileMode } from './host-permissions';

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
}

/**
 * The skills one session gets: the agent's own (its template's and the ones
 * attached to it), then the skills of its service grants (GitHub's, say). A
 * grant skill with the same name as one of the agent's is dropped, since
 * attaching a skill is the owner's choice for this agent, and `onClash` is told
 * the name (never the content).
 */
export function sessionSkills(
  agentSkills: readonly ManagedSkill[],
  serviceSkills: readonly ManagedSkill[],
  onClash: (name: string) => void = (name) =>
    console.warn(
      `The agent has its own skill named ${JSON.stringify(name)}, so the skill of the service grant with that name is left out.`
    )
): ManagedSkill[] {
  const names = new Set(agentSkills.map((skill) => skill.name));
  const granted = serviceSkills.filter((skill) => {
    if (!names.has(skill.name)) return true;
    onClash(skill.name);
    return false;
  });
  return [...agentSkills, ...granted];
}

/** Reject empty, absolute, backslash, parent-traversing, trailing-slash, colon, or `SKILL.md`-colliding paths. */
export function isSafeSkillFilePath(relPath: string): boolean {
  if (
    !relPath ||
    relPath.endsWith('/') ||
    relPath.includes('\\') ||
    relPath.includes('\0') ||
    relPath.includes(':') ||
    /[\p{Cc}\p{Cf}\u007f\u00a0\u2028\u2029\u3164]/u.test(relPath) ||
    isAbsolute(relPath)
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

/** Write one skill (`SKILL.md` plus any validated companion files) into `dir`. */
export async function writeSkillBundle(dir: string, skill: ManagedSkill): Promise<void> {
  await mkdir(dir, { recursive: true });
  await writeFile(join(dir, 'SKILL.md'), skill.content, 'utf8');
  if (!skill.files) return;
  for (const [relPath, content] of Object.entries(skill.files)) {
    if (!isSafeSkillFilePath(relPath)) continue;
    const normalized = posix.normalize(relPath);
    const target = join(dir, ...normalized.split('/'));
    await mkdir(dirname(target), { recursive: true });
    await writeFile(target, content, 'utf8');
    if (process.platform !== 'win32' && isExecutableSkillFile(normalized)) {
      await chmod(target, fileMode(0o700));
    }
  }
}

/**
 * Removes whatever is at `path` unless it is a real directory: a symbolic
 * link (which is removed, never followed), a file or anything else. So a link
 * planted where Switch keeps a session's skills cannot have Switch prune,
 * write or let the agent read somewhere else.
 */
async function removeUnlessDirectory(path: string): Promise<void> {
  const found = await lstat(path).catch(() => null);
  if (found && !found.isDirectory()) await rm(path, { force: true });
}

/**
 * Sync a set of skills into `skillsRoot/<name>/...`, pruning any stale entries
 * from previous runs. Returns the list of materialized skill directories.
 */
async function syncSkillsDir(
  skillsRoot: string,
  skills: readonly ManagedSkill[]
): Promise<Array<{ skill: ManagedSkill; dir: string }>> {
  await removeUnlessDirectory(skillsRoot);
  const existing = await readdir(skillsRoot, { withFileTypes: true }).catch(() => null);
  const wanted = new Set<string>();
  const written: Array<{ skill: ManagedSkill; dir: string }> = [];
  await mkdir(skillsRoot, { recursive: true, mode: dirMode(0o700) });
  await chmod(skillsRoot, dirMode(0o700));
  for (const skill of skills) {
    if (!SKILL_NAME_RE.test(skill.name) || RESERVED_SKILL_NAMES.has(skill.name)) continue;
    wanted.add(skill.name);
    const dir = join(skillsRoot, skill.name);
    await rm(dir, { recursive: true, force: true });
    await writeSkillBundle(dir, skill);
    written.push({ skill, dir });
  }
  if (existing) {
    for (const entry of existing) {
      if (!wanted.has(entry.name)) {
        await rm(join(skillsRoot, entry.name), { recursive: true, force: true });
      }
    }
  }
  return written;
}

function claudeSkillsPluginDir(root: string, sessionId: string): string {
  const key = createHash('sha256').update(sessionId).digest('hex');
  return join(root, 'provider-home', 'claude-skills-plugin', key);
}

/** Remove the session-only local Claude Code plugin directory when the session ends. */
export async function removeClaudeSkillsPlugin(root: string, sessionId: string): Promise<void> {
  await rm(claudeSkillsPluginDir(root, sessionId), { recursive: true, force: true });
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
  const pluginDir = claudeSkillsPluginDir(root, sessionId);
  const filtered = skills.filter(
    (s) => SKILL_NAME_RE.test(s.name) && !RESERVED_SKILL_NAMES.has(s.name)
  );
  if (filtered.length === 0) {
    await rm(pluginDir, { recursive: true, force: true });
    return null;
  }
  const manifestDir = join(pluginDir, '.claude-plugin');
  await removeUnlessDirectory(pluginDir);
  await mkdir(pluginDir, { recursive: true, mode: dirMode(0o700) });
  await chmod(pluginDir, dirMode(0o700));
  await removeUnlessDirectory(manifestDir);
  await mkdir(manifestDir, { recursive: true, mode: dirMode(0o700) });
  await writeFile(
    join(manifestDir, 'plugin.json'),
    JSON.stringify(
      {
        name: 'switch-skills',
        description: 'Skills delivered by Switch for this session.',
      },
      null,
      2
    ),
    'utf8'
  );
  await syncSkillsDir(join(pluginDir, 'skills'), filtered);
  return pluginDir;
}

function sessionSkillsDir(root: string): string {
  return join(root, 'provider-home', 'switch-skills');
}

/**
 * For providers with no session-only skills folder of their own (ACP
 * providers, Pi): write the session's skills to `<root>/provider-home/switch-skills`,
 * outside the agent's working directory and the person's own skill folders,
 * so the agent can read them with its file tools and run their scripts.
 * Returns the folder and each skill's directory, or null when there are none.
 */
export async function prepareSessionSkillsDir(
  root: string,
  skills: readonly ManagedSkill[]
): Promise<{ dir: string; written: Array<{ skill: ManagedSkill; dir: string }> } | null> {
  const dir = sessionSkillsDir(root);
  const written = await syncSkillsDir(dir, skills);
  if (written.length > 0) return { dir, written };
  await rm(dir, { recursive: true, force: true });
  return null;
}

/** Remove the session's skills folder when the session ends. */
export async function removeSessionSkillsDir(root: string): Promise<void> {
  await rm(sessionSkillsDir(root), { recursive: true, force: true });
}

/**
 * Extract the `description` field from a `SKILL.md` YAML frontmatter block,
 * supporting single-line, quoted, and folded/literal multiline scalars.
 */
export function parseSkillDescription(content: string): string {
  const match = content.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
  if (!match) return '';
  const lines = match[1]!.split(/\r?\n/);
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;
    const keyMatch = line.match(/^description:\s*(.*)$/);
    if (!keyMatch) continue;
    const rest = keyMatch[1]!.trim();
    if (rest && rest !== '>' && rest !== '>-' && rest !== '|' && rest !== '|-') {
      return rest.replace(/^['"]|['"]$/g, '').trim();
    }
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
    return collected.join(' ').trim();
  }
  return '';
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
    'These skills are delivered by Switch for this session. When a task calls for one, read its SKILL.md with your file tools; paths in it are relative to its folder, and the scripts beside it are runnable. The `read_skill` tool on the `switch` MCP server also reads the skills attached to this agent.',
    ...bullets,
  ].join('\n');
}
