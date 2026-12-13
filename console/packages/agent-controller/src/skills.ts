import { lstat, mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { isSafeId } from '@switch-console/agent-providers';

async function isSymlink(path: string): Promise<boolean> {
  const info = await lstat(path).catch(() => null);
  return info !== null && info.isSymbolicLink();
}

/**
 * Sync template/agent skills into `<cwd>/.switch/skills/<name>/SKILL.md`,
 * writing `<cwd>/.switch/.gitignore` (`*`) so user repositories ignore Switch's
 * managed folder, and pruning stale skill directories when skills are removed.
 * When `skills` is empty and `.switch/skills` does not exist yet, does nothing
 * so workspaces with no skills stay untouched.
 */
export async function syncDefinitionSkills(
  cwd: string,
  skills: ReadonlyArray<{ name: string; content: string }>
): Promise<void> {
  const switchDir = join(cwd, '.switch');
  const gitignorePath = join(switchDir, '.gitignore');
  const skillsRoot = join(switchDir, 'skills');
  if (
    (await isSymlink(switchDir)) ||
    (await isSymlink(gitignorePath)) ||
    (await isSymlink(skillsRoot))
  ) {
    return;
  }
  const existing = await readdir(skillsRoot, { withFileTypes: true }).catch(() => null);
  if (skills.length === 0) {
    if (existing) {
      // Only clean `.switch/skills` when `.switch/.gitignore` confirms Switch created it.
      const gitignore = await readFile(gitignorePath, 'utf8').catch(() => null);
      if (gitignore !== null && gitignore.trim() === '*') {
        for (const entry of existing) {
          await rm(join(skillsRoot, entry.name), { recursive: true, force: true });
        }
      }
    }
    return;
  }
  const wanted = new Set(skills.map((s) => s.name));
  await mkdir(skillsRoot, { recursive: true });
  await writeFile(gitignorePath, '*\n', 'utf8');
  for (const skill of skills) {
    if (!isSafeId(skill.name)) continue;
    const dir = join(skillsRoot, skill.name);
    if (await isSymlink(dir)) continue;
    await mkdir(dir, { recursive: true });
    const skillPath = join(dir, 'SKILL.md');
    if (await isSymlink(skillPath)) continue;
    await writeFile(skillPath, skill.content, 'utf8');
  }
  if (existing) {
    for (const entry of existing) {
      if (!wanted.has(entry.name)) {
        await rm(join(skillsRoot, entry.name), { recursive: true, force: true });
      }
    }
  }
}
