import { stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { claudeConfigDir } from '../claude/cli-conversations';
import { codexSourceHome } from '../codex/home';
import { RESERVED_SKILL_NAMES, type ManagedSkill } from './managed-skills';

/**
 * Where a provider finds skills of its own that can share a name with a
 * Switch skill. `repo` are folders relative to each directory from `cwd` up
 * to the root of the git repository it is in (only `cwd` when it is in none),
 * nearest first; `home` are the person's own, each `hidden` where the
 * session's home leaves out an entry Switch writes a skill of the same name
 * for (Codex's and OpenCode's own skills folders, linked in one entry at a
 * time), so the agent never sees theirs.
 */
export interface SkillFolders {
  cwd: string;
  repo: string[];
  home: Array<{ dir: string; hidden: boolean }>;
}

/**
 * A home folder a CLI is given in a variable, read as Qwen Code and DeepSeek
 * Harness read theirs: `~` and `~/…` from the person's home, a relative path
 * from the working directory. `fallback` when the variable is unset.
 */
function configuredHome(
  value: string | undefined,
  fallback: string,
  cwd: string,
  home: string
): string {
  const configured = value?.trim();
  if (!configured) return fallback;
  if (configured === '~') return home;
  if (/^~[/\\]/.test(configured)) return join(home, configured.slice(2));
  return resolve(cwd, configured);
}

/**
 * The skill folders `provider` reads besides Switch's, for the session started
 * in `cwd`: its repository's from there up to the git root, not a repository
 * the agent moves into later.
 */
export function skillFolders(
  provider: string,
  cwd: string,
  env: Readonly<Record<string, string | undefined>>
): SkillFolders {
  const home = env.HOME || homedir();
  const agents = join(home, '.agents', 'skills');
  const repo = (...dirs: string[]) => dirs.map((dir) => join(dir, 'skills'));
  const folders = ((): Omit<SkillFolders, 'cwd'> => {
    switch (provider) {
      case 'claude':
        return {
          repo: repo('.claude'),
          // As the Claude adapter finds its config folder.
          home: [{ dir: join(claudeConfigDir({ ...env, HOME: home }), 'skills'), hidden: false }],
        };
      case 'codex':
        return {
          repo: repo('.agents', '.codex'),
          home: [
            { dir: join(codexSourceHome(env), 'skills'), hidden: true },
            { dir: agents, hidden: false },
          ],
        };
      case 'opencode': {
        const config = join(env.XDG_CONFIG_HOME || join(home, '.config'), 'opencode', 'skills');
        return {
          repo: [...repo('.opencode', '.claude', '.agents'), join('.opencode', 'skill')],
          home: [
            { dir: config, hidden: true },
            // OpenCode 1.18 reads these directly and parses every skill file at
            // once, so either copy of a duplicate name can win
            // (packages/opencode/src/skill/index.ts: discoverSkills, then
            // `add` with `concurrency: "unbounded"`).
            { dir: agents, hidden: false },
            { dir: join(home, '.claude', 'skills'), hidden: false },
          ],
        };
      }
      case 'copilot':
        // Copilot reads the person's own before COPILOT_SKILLS_DIRS, so a home
        // copy wins there; the agent is told to use the Switch one.
        return {
          repo: repo('.github', '.agents', '.claude'),
          home: [
            { dir: join(env.COPILOT_HOME || join(home, '.copilot'), 'skills'), hidden: false },
            { dir: agents, hidden: false },
          ],
        };
      case 'junie':
        return {
          repo: repo('.junie', '.agents'),
          home: [
            { dir: join(env.JUNIE_HOME || join(home, '.junie'), 'skills'), hidden: false },
            { dir: agents, hidden: false },
          ],
        };
      case 'mistral-vibe':
        return {
          repo: repo('.vibe', '.agents'),
          home: [
            { dir: join(env.VIBE_HOME || join(home, '.vibe'), 'skills'), hidden: false },
            { dir: agents, hidden: false },
          ],
        };
      case 'qwen':
        return {
          repo: repo('.qwen', '.agents'),
          home: [
            {
              dir: join(configuredHome(env.QWEN_HOME, join(home, '.qwen'), cwd, home), 'skills'),
              hidden: false,
            },
            { dir: agents, hidden: false },
          ],
        };
      case 'deepseek-harness':
        return {
          repo: repo('.dsh', '.agents'),
          home: [
            {
              dir: join(configuredHome(env.DSH_HOME, join(home, '.dsh'), cwd, home), 'skills'),
              hidden: false,
            },
            {
              dir: join(
                configuredHome(env.DSH_AGENTS_HOME, join(home, '.agents'), cwd, home),
                'skills'
              ),
              hidden: false,
            },
          ],
        };
      case 'antigravity':
        return {
          repo: repo('.agents', '.agent'),
          home: [
            { dir: agents, hidden: false },
            { dir: join(home, '.gemini', 'config', 'skills'), hidden: false },
          ],
        };
      case 'pi':
        return {
          repo: repo('.pi', '.agents'),
          home: [
            {
              dir: join(env.PI_CODING_AGENT_DIR || join(home, '.pi', 'agent'), 'skills'),
              hidden: false,
            },
            { dir: agents, hidden: false },
          ],
        };
      // The providers that get the list: what each reads (`provider-skills`).
      case 'cursor':
        return {
          repo: repo('.agents', '.cursor', '.claude', '.codex'),
          home: ['.agents', '.cursor', '.claude', '.codex'].map((dir) => ({
            dir: join(home, dir, 'skills'),
            hidden: false,
          })),
        };
      case 'kiro':
        return {
          repo: repo('.kiro', '.agents'),
          home: [
            { dir: join(home, '.kiro', 'skills'), hidden: false },
            { dir: agents, hidden: false },
          ],
        };
      case 'droid':
        return {
          repo: repo('.factory', '.agents', '.agent'),
          home: [
            { dir: join(env.FACTORY_HOME_OVERRIDE || home, '.factory', 'skills'), hidden: false },
            { dir: agents, hidden: false },
            { dir: join(home, '.agent', 'skills'), hidden: false },
          ],
        };
      case 'hermes':
        return {
          repo: repo('.hermes', '.agents'),
          home: [{ dir: join(env.HERMES_HOME || join(home, '.hermes'), 'skills'), hidden: false }],
        };
      case 'cline':
        return {
          repo: repo('.clinerules', '.cline', '.claude', '.agents'),
          home: [
            { dir: join(env.CLINE_DIR || join(home, '.cline'), 'skills'), hidden: false },
            { dir: agents, hidden: false },
          ],
        };
      case 'goose': {
        const config = env.XDG_CONFIG_HOME || join(home, '.config');
        return {
          repo: repo('.agents', '.goose', '.claude'),
          home: [
            { dir: agents, hidden: false },
            { dir: join(config, 'goose', 'skills'), hidden: false },
            { dir: join(home, '.claude', 'skills'), hidden: false },
            { dir: join(config, 'agents', 'skills'), hidden: false },
          ],
        };
      }
      default:
        return { repo: repo('.agents'), home: [{ dir: agents, hidden: false }] };
    }
  })();
  return { cwd, ...folders };
}

/** The directories from `cwd` up to its git repository's root, nearest first; only `cwd` outside a repository. */
async function repositoryLevels(cwd: string): Promise<string[]> {
  const levels: string[] = [];
  for (let dir = resolve(cwd); ;) {
    levels.push(dir);
    if (
      await stat(join(dir, '.git')).then(
        () => true,
        () => false
      )
    )
      return levels;
    const parent = dirname(dir);
    if (parent === dir) return [resolve(cwd)];
    dir = parent;
  }
}

/** A Switch skill that shares its name with one in `path`, a skill folder of the person's. */
export interface SkillClash {
  name: string;
  path: string;
}

export interface SkillPrecedence {
  /** The Switch skills to write: all but those the repository has its own of. */
  skills: ManagedSkill[];
  /** Switch skills left out because the repository has a skill of that name. */
  repo: SkillClash[];
  /** Switch skills written although the person's home has one of that name, which the agent may still see. */
  home: SkillClash[];
}

async function hasSkill(dir: string, name: string): Promise<boolean> {
  return stat(join(dir, name, 'SKILL.md')).then(
    (found) => found.isFile(),
    () => false
  );
}

/**
 * One rule for every provider, highest first: a skill in the session's
 * repository, then the Switch skill, then one in the person's home folders.
 * Nothing in the person's folders is changed; each clash is logged by name.
 */
export async function applySkillPrecedence(
  skills: readonly ManagedSkill[],
  folders: SkillFolders,
  log: (message: string) => void = console.warn
): Promise<SkillPrecedence> {
  const result: SkillPrecedence = { skills: [], repo: [], home: [] };
  const levels = await repositoryLevels(folders.cwd);
  // A repository folder that is also one of the person's home folders (the
  // agent working in their home, or under a dotfiles repository there) is
  // theirs, not the repository's.
  const homeDirs = new Set(folders.home.map((folder) => resolve(folder.dir)));
  const repoDirs = levels
    .flatMap((level) => folders.repo.map((dir) => join(level, dir)))
    .filter((dir) => !homeDirs.has(resolve(dir)));
  for (const skill of skills) {
    if (RESERVED_SKILL_NAMES.has(skill.name)) {
      result.skills.push(skill);
      continue;
    }
    // A connection's skill (`connectionSkill`) is always written. Should a
    // skill of the repository's or the person's have its very name, the agent
    // is told where Switch's copy is, as for a home clash.
    if (skill.fromConnection) {
      result.skills.push(skill);
      for (const dir of [...repoDirs, ...folders.home.map((folder) => folder.dir)])
        if (await hasSkill(dir, skill.name)) {
          log(
            `Another skill is named ${JSON.stringify(skill.name)}, as a connection's skill is; the connection's is used.`
          );
          result.home.push({ name: skill.name, path: join(dir, skill.name, 'SKILL.md') });
          break;
        }
      continue;
    }
    let inRepo: string | undefined;
    for (const dir of repoDirs)
      if (await hasSkill(dir, skill.name)) {
        inRepo = dir;
        break;
      }
    if (inRepo !== undefined) {
      result.repo.push({ name: skill.name, path: join(inRepo, skill.name, 'SKILL.md') });
      log(
        `The repository has its own skill named ${JSON.stringify(skill.name)}, so the Switch skill with that name is left out.`
      );
      continue;
    }
    result.skills.push(skill);
    // Every home folder is looked at: a copy the session hides does not stop
    // the agent seeing one in another folder, which it is told about.
    let logged = false;
    for (const { dir, hidden } of folders.home) {
      if (!(await hasSkill(dir, skill.name))) continue;
      if (!logged)
        log(
          `The person has their own skill named ${JSON.stringify(skill.name)}; the Switch skill with that name is used.`
        );
      logged = true;
      if (!hidden) {
        result.home.push({ name: skill.name, path: join(dir, skill.name, 'SKILL.md') });
        break;
      }
    }
  }
  return result;
}

/**
 * What the agent is told about the clashes, or null for none. `switchSkill`
 * says how to reach Switch's copy of a name: its namespaced name where the
 * CLI keeps Switch's skills apart (Claude's `switch-skills:<name>`), else the
 * absolute path of its SKILL.md, since a person's same-name skill can win
 * where the CLI loads skills by name. The person's own paths are not shown.
 */
export function skillPrecedenceContext(
  precedence: SkillPrecedence,
  switchSkill: (name: string) => { name: string } | { path: string }
): string | null {
  const lines = [
    ...precedence.repo.map(
      ({ name, path }) =>
        `- This repository has its own skill ${name} (\`${path}\`), so the Switch skill ${name} isn't loaded. Use the repository's.`
    ),
    ...precedence.home.map(({ name }) => {
      const reach = switchSkill(name);
      return 'name' in reach
        ? `- You have your own skill named ${name}, as does Switch. Use Switch's, \`${reach.name}\`.`
        : `- You have your own skill named ${name}, as does Switch. Use Switch's: open \`${reach.path}\` with your file-read tool, rather than loading ${name} with a skill tool, which may give you your own.`;
    }),
  ];
  return lines.length ? ['## Skills with the same name', '', ...lines].join('\n') : null;
}
