import { createHash } from 'node:crypto';
import { chmod, mkdir, readdir, rm, stat, writeFile } from 'node:fs/promises';
import { dirname, isAbsolute, join, posix } from 'node:path';
import { z } from 'zod';
import { dirMode } from './host-permissions';

export const SKILL_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
export const RESERVED_SKILL_NAMES = new Set(['switch']);

export const managedSkillSchema = z.strictObject({
  name: z.string().regex(SKILL_NAME_RE),
  content: z.string(),
  /** Optional extra files relative to the skill folder (e.g. `templates/checklist.md`). */
  files: z.record(z.string(), z.string()).optional(),
});

export type ManagedSkill = z.infer<typeof managedSkillSchema>;

/** Reject empty, absolute, backslash, parent-traversing, or `SKILL.md`-colliding paths. */
export function isSafeSkillFilePath(relPath: string): boolean {
  if (!relPath || relPath.includes('\\') || relPath.includes('\0') || isAbsolute(relPath)) {
    return false;
  }
  const normalized = posix.normalize(relPath);
  if (
    !normalized ||
    normalized === '.' ||
    normalized === '..' ||
    normalized.startsWith('../') ||
    normalized.startsWith('/') ||
    normalized.toLowerCase() === 'skill.md'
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
  }
}

/**
 * Sync a set of skills into `skillsRoot/<name>/...`, pruning any stale entries
 * from previous runs. Returns the list of materialized skill directories.
 */
async function syncSkillsDir(
  skillsRoot: string,
  skills: readonly ManagedSkill[]
): Promise<Array<{ skill: ManagedSkill; dir: string }>> {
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

const CLAUDE_PLUGIN_STALE_MS = 24 * 60 * 60 * 1000;

/** Remove stale session plugin dirs left behind by finished or crashed sessions. */
async function pruneStaleClaudePlugins(pluginsRoot: string, keepKey: string): Promise<void> {
  const entries = await readdir(pluginsRoot, { withFileTypes: true }).catch(() => null);
  if (!entries) return;
  const cutoff = Date.now() - CLAUDE_PLUGIN_STALE_MS;
  for (const entry of entries) {
    if (entry.name === keepKey) continue;
    const candidate = join(pluginsRoot, entry.name);
    const info = await stat(candidate).catch(() => null);
    if (info && info.mtimeMs < cutoff) {
      await rm(candidate, { recursive: true, force: true }).catch(() => undefined);
    }
  }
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
  const key = createHash('sha256').update(sessionId).digest('hex');
  const pluginsRoot = join(root, 'provider-home', 'claude-skills-plugin');
  const pluginDir = join(pluginsRoot, key);
  await pruneStaleClaudePlugins(pluginsRoot, key);
  const filtered = skills.filter(
    (s) => SKILL_NAME_RE.test(s.name) && !RESERVED_SKILL_NAMES.has(s.name)
  );
  if (filtered.length === 0) {
    await rm(pluginDir, { recursive: true, force: true });
    return null;
  }
  const manifestDir = join(pluginDir, '.claude-plugin');
  await mkdir(pluginDir, { recursive: true, mode: dirMode(0o700) });
  await chmod(pluginDir, dirMode(0o700));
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
 * For providers without native session-scoped skill discovery (ACP providers,
 * pi), build a compact progressive-disclosure index for `systemContext` that
 * directs the agent to fetch the full `SKILL.md` (and any companion files) via
 * the `read_skill` tool on the `switch` MCP server. No host files are written.
 */
export function buildFallbackSkillsContext(skills: readonly ManagedSkill[]): string | null {
  const filtered = skills.filter(
    (s) => SKILL_NAME_RE.test(s.name) && !RESERVED_SKILL_NAMES.has(s.name)
  );
  if (filtered.length === 0) return null;
  const bullets = filtered.map((skill) => {
    const desc = parseSkillDescription(skill.content);
    return desc
      ? `- **${skill.name}** — ${desc} (call \`read_skill\` with \`name: "${skill.name}"\` when relevant)`
      : `- **${skill.name}** (call \`read_skill\` with \`name: "${skill.name}"\` when relevant)`;
  });
  return [
    '## Available Switch skills (read on demand)',
    '',
    'These skills are delivered by Switch for this session. Call the `read_skill` tool on the `switch` MCP server to load a skill (and any companion files) only when the task calls for it:',
    ...bullets,
  ].join('\n');
}
