import { mkdir, mkdtemp, writeFile } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { parse, type ParseError } from 'jsonc-parser/lib/esm/main.js';
import { writeSkillBundle } from '../host/managed-skills';
import { linkHomeAsset, linkSkills, optionalText } from '../host/provider-home';
import { removeTree, removeTreeSync } from '../host/replace-file';
import {
  applySkillPrecedence,
  skillFolders,
  skillPrecedenceContext,
} from '../host/skill-precedence';
import { onProviderTermination } from '../provider-process';
import type { OpencodeConfigFile, OpencodePermissionRule } from './config';
import type { OpencodeSkill } from './server';

export const MANAGED_SKILLS_DIRNAME = 'managed-skills';

const homeCleanups = new Map<string, () => void>();

/**
 * Removes an isolated OpenCode config home created by `prepareOpencodeHome`
 * and unregisters its termination-signal cleanup.
 */
export async function removeOpencodeHome(configHome: string): Promise<void> {
  homeCleanups.get(configHome)?.();
  homeCleanups.delete(configHome);
  // Its managed skills are read-only, which Windows won't delete as they are.
  await removeTree(configHome);
}

/**
 * Per-session rules allowing OpenCode to read companion files inside the
 * session's isolated `managed-skills` directory without prompting for
 * `external_directory`.
 */
export function managedSkillsPermissionRules(configHome: string): OpencodePermissionRule[] {
  const skillRoot = join(configHome, MANAGED_SKILLS_DIRNAME);
  return [
    { permission: 'external_directory', pattern: skillRoot, action: 'allow' },
    { permission: 'external_directory', pattern: `${skillRoot}/*`, action: 'allow' },
    { permission: 'external_directory', pattern: `${skillRoot}/**`, action: 'allow' },
  ];
}

export async function prepareOpencodeHome(
  config: OpencodeConfigFile,
  sessionSkills: OpencodeSkill[],
  env: Record<string, string>,
  cwd: string
): Promise<string> {
  // A skill the repository has its own of is left out (`applySkillPrecedence`).
  const precedence = await applySkillPrecedence(sessionSkills, skillFolders('opencode', cwd, env));
  const { skills } = precedence;
  const source = join(env.XDG_CONFIG_HOME || join(env.HOME || homedir(), '.config'), 'opencode');
  let inherited: Record<string, unknown> = {};
  for (const filename of ['config.json', 'opencode.json', 'opencode.jsonc']) {
    const text = await optionalText(join(source, filename));
    if (text === null) continue;
    const errors: ParseError[] = [];
    const value: unknown = parse(text, errors, { allowTrailingComma: true });
    if (errors.length || !value || typeof value !== 'object' || Array.isArray(value))
      throw new Error(`Invalid OpenCode ${filename}.`);
    inherited = { ...inherited, ...value };
  }
  const object = (value: unknown): Record<string, unknown> => {
    if (value === undefined) return {};
    if (!value || typeof value !== 'object' || Array.isArray(value))
      throw new Error('Invalid OpenCode configuration object.');
    return value as Record<string, unknown>;
  };
  for (const key of ['instructions', 'plugin']) {
    const values = inherited[key];
    if (!Array.isArray(values)) continue;
    inherited[key] = values.map((value: unknown) => {
      if (typeof value !== 'string') return value;
      if (key === 'plugin' && !value.startsWith('.')) return value;
      return isAbsolute(value) || value.startsWith('~') || /^https?:/.test(value)
        ? value
        : resolve(source, value);
    });
  }
  const configHome = await mkdtemp(join(tmpdir(), 'switch-opencode-'));
  homeCleanups.set(
    configHome,
    onProviderTermination(() => {
      homeCleanups.delete(configHome);
      // Its managed skills are read-only, which Windows won't delete as they are.
      removeTreeSync(configHome);
    })
  );
  try {
    const target = join(configHome, 'opencode');
    await mkdir(target, { recursive: true, mode: 0o700 });
    const settings: Record<string, unknown> = {
      ...inherited,
      ...config,
      mcp: { ...object(inherited.mcp), ...config.mcp },
      permission:
        typeof inherited.permission === 'string'
          ? inherited.permission
          : { ...config.permission, ...object(inherited.permission) },
    };
    for (const name of ['agents', 'commands', 'plugins'])
      await linkHomeAsset(join(source, name), join(target, name));
    await mkdir(join(target, 'skills'));
    await linkSkills(
      join(source, 'skills'),
      join(target, 'skills'),
      new Set(skills.map((skill) => skill.name))
    );
    // Managed skills use a separate search directory so user files are never overwritten.
    const nativeSkills = object(inherited.skills);
    const paths = nativeSkills.paths ?? [];
    if (!Array.isArray(paths) || paths.some((path) => typeof path !== 'string'))
      throw new Error('Invalid OpenCode skill paths.');
    const skillPaths = paths.map((path: string) =>
      path.startsWith('~') ? path : resolve(source, path)
    );
    if (inherited.skills !== undefined) settings.skills = { ...nativeSkills, paths: skillPaths };
    if (skills.length) {
      const skillRoot = join(configHome, MANAGED_SKILLS_DIRNAME);
      await mkdir(skillRoot, { mode: 0o700 });
      for (const skill of skills) {
        if (!/^[a-zA-Z0-9_-]+$/.test(skill.name)) throw new Error('Invalid managed skill name.');
        const dir = join(skillRoot, skill.name);
        await writeSkillBundle(dir, skill);
      }
      settings.skills = {
        ...nativeSkills,
        paths: [...skillPaths, skillRoot],
      };
      // Allow reading companion files under the session's managed-skills folder
      // without triggering OpenCode's external_directory prompt.
      const allowManagedSkills = {
        [skillRoot]: 'allow',
        [`${skillRoot}/*`]: 'allow',
        [`${skillRoot}/**`]: 'allow',
      };
      if (typeof settings.permission === 'string') {
        if (settings.permission !== 'allow') {
          settings.permission = {
            '*': settings.permission,
            external_directory: { '*': settings.permission, ...allowManagedSkills },
          };
        }
      } else {
        const perm = object(settings.permission);
        const existingExternal = perm.external_directory;
        if (existingExternal !== 'allow') {
          perm.external_directory = {
            ...(typeof existingExternal === 'string'
              ? { '*': existingExternal }
              : object(existingExternal)),
            ...allowManagedSkills,
          };
          settings.permission = perm;
        }
      }
    }
    // What the agent is told about same-name skills, as an instructions file
    // OpenCode loads with its own: only this home knows where Switch's copies are.
    const clashes = skillPrecedenceContext(precedence, (name) => ({
      path: join(configHome, MANAGED_SKILLS_DIRNAME, name, 'SKILL.md'),
    }));
    if (clashes) {
      const notes = join(target, 'switch-skill-clashes.md');
      await writeFile(notes, clashes, { mode: 0o600 });
      settings.instructions = [
        ...(Array.isArray(settings.instructions) ? settings.instructions : []),
        notes,
      ];
    }
    await writeFile(join(target, 'opencode.json'), JSON.stringify(settings), { mode: 0o600 });
    return configHome;
  } catch (error) {
    await removeOpencodeHome(configHome);
    throw error;
  }
}
