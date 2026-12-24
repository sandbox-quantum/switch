import { randomUUID } from 'node:crypto';
import { open, rename, rm, unlink } from 'node:fs/promises';
import { join } from 'node:path';
import { z } from 'zod';
import type { SharedHostConfig } from './shared-config';
import { skillIndexSchema, skillRefSchema } from './skill-pieces';
import { readUntrusted } from './untrusted-file';

/**
 * Where a host root keeps the names of its skills by digest, beside its
 * `config.json`: an agent's index (`execution.skillIndex`), or a session's
 * refs (`execution.skillRefs`). They live in memory on the config but are
 * never written into `config.json`, so nothing in it is a key an older
 * controller or host refuses: either can read the config back after a
 * downgrade, and finds its skills missing rather than the agent unreadable.
 */
export const SKILL_INDEX_FILE = 'skill-index.json';
/** Far past the most an index names (Core's count limits), never a skill's size. */
const SKILL_INDEX_FILE_MAX_BYTES = 1024 * 1024;

export const skillIndexFileSchema = z.strictObject({
  index: skillIndexSchema.optional(),
  refs: z.array(skillRefSchema).max(4096).optional(),
});
export type SkillIndexFile = z.infer<typeof skillIndexFileSchema>;

/** `config` as `config.json` holds it, and what goes in `skill-index.json` beside it (null: none). */
export function splitSkillIndex(config: SharedHostConfig): {
  config: SharedHostConfig;
  skills: SkillIndexFile | null;
} {
  const execution = config.execution;
  if (!execution || (execution.skillIndex === undefined && execution.skillRefs === undefined))
    return { config, skills: null };
  const { skillIndex, skillRefs, ...rest } = execution;
  return {
    config: { ...config, execution: rest },
    skills: {
      ...(skillIndex ? { index: skillIndex } : {}),
      ...(skillRefs ? { refs: skillRefs } : {}),
    },
  };
}

/**
 * Writes or removes `skill-index.json` in `root` at once. A writer that also
 * writes the config beside it stages it instead (`stageSkillIndexFile`), so
 * the two change together.
 */
export async function writeSkillIndexFile(
  root: string,
  skills: SkillIndexFile | null,
  write: (path: string, text: string) => Promise<void> = writeAtomic
): Promise<void> {
  const path = join(root, SKILL_INDEX_FILE);
  if (skills === null) {
    await unlink(path).catch((error: NodeJS.ErrnoException) => {
      if (error.code !== 'ENOENT') throw error;
    });
    return;
  }
  await write(path, JSON.stringify(skillIndexFileSchema.parse(skills)));
}

/** A `skill-index.json` written aside, put in place only once its config is. */
export type StagedSkillIndex = {
  /** Puts it in place (or removes the old one, for none): right after its config commits. */
  commit(): Promise<void>;
  /** Drops it, leaving what was there: its config didn't commit. */
  abandon(): Promise<void>;
};

/**
 * Prepares `skill-index.json` for `root` beside where it goes, so it and the
 * `config.json` it goes with change together: `commit` once the config is in
 * place, `abandon` when it never is, which leaves the old pair as it was.
 */
export async function stageSkillIndexFile(
  root: string,
  skills: SkillIndexFile | null,
  write: (path: string, text: string) => Promise<void> = writeFileOnce
): Promise<StagedSkillIndex> {
  const path = join(root, SKILL_INDEX_FILE);
  if (skills === null)
    return {
      commit: async () => {
        await unlink(path).catch((error: NodeJS.ErrnoException) => {
          if (error.code !== 'ENOENT') throw error;
        });
      },
      abandon: async () => {},
    };
  const temporary = `${path}.${randomUUID()}`;
  try {
    await write(temporary, JSON.stringify(skillIndexFileSchema.parse(skills)));
  } catch (error) {
    await unlink(temporary).catch(() => {});
    throw error;
  }
  let committed = false;
  return {
    commit: async () => {
      if (committed) return;
      try {
        await rename(temporary, path);
        committed = true;
      } catch (error) {
        await unlink(temporary).catch(() => {});
        throw error;
      }
    },
    abandon: async () => {
      await unlink(temporary).catch(() => {});
    },
  };
}

async function writeFileOnce(path: string, text: string): Promise<void> {
  const file = await open(path, 'wx', 0o600);
  try {
    await file.writeFile(text);
    await file.sync();
  } finally {
    await file.close();
  }
}

/**
 * `config` read from `root`, with the skills `skill-index.json` names put
 * back on it. A file that is missing, unreadable or malformed names none: the
 * agent starts without those skills rather than not at all.
 */
export async function withSkillIndexFile(
  root: string,
  config: SharedHostConfig
): Promise<SharedHostConfig> {
  if (!config.execution) return config;
  const skills = await readSkillIndexFile(root);
  if (!skills) {
    // A damaged one names nothing, and would be read (and warned about) on
    // every check: it goes, once. The next write of this root's config
    // writes a good one where it should have one.
    if ((await skillIndexFileState(root)) === 'damaged')
      await rm(join(root, SKILL_INDEX_FILE), { recursive: true, force: true }).catch(() => {});
    return config;
  }
  const execution = { ...config.execution };
  if (skills.index && execution.skillIndex === undefined) execution.skillIndex = skills.index;
  if (skills.refs && execution.skillRefs === undefined) execution.skillRefs = skills.refs;
  return { ...config, execution };
}

/**
 * Whether `skill-index.json` in `root` is there and reads: `damaged` when it
 * is there but unreadable or malformed, which leaves its agent without its
 * skills.
 */
export async function skillIndexFileState(
  root: string
): Promise<'present' | 'missing' | 'damaged'> {
  let text: string | null;
  try {
    text = await readUntrusted(join(root, SKILL_INDEX_FILE), {
      maxBytes: SKILL_INDEX_FILE_MAX_BYTES,
      within: root,
    });
  } catch {
    return 'damaged';
  }
  if (text === null) return 'missing';
  try {
    skillIndexFileSchema.parse(JSON.parse(text));
    return 'present';
  } catch {
    return 'damaged';
  }
}

/**
 * What `skill-index.json` in `root` names, or null when it is missing,
 * unreadable or malformed (said in the log): what a config there was last
 * written with.
 */
export async function readSkillIndexFile(root: string): Promise<SkillIndexFile | null> {
  let text: string | null;
  try {
    text = await readUntrusted(join(root, SKILL_INDEX_FILE), {
      maxBytes: SKILL_INDEX_FILE_MAX_BYTES,
      within: root,
    });
  } catch (error) {
    console.warn(`The skill index beside ${root}/config.json is unreadable: ${String(error)}`);
    return null;
  }
  if (text === null) return null;
  try {
    return skillIndexFileSchema.parse(JSON.parse(text));
  } catch (error) {
    console.warn(`The skill index beside ${root}/config.json is malformed: ${String(error)}`);
    return null;
  }
}

async function writeAtomic(path: string, text: string): Promise<void> {
  const temporary = `${path}.${randomUUID()}`;
  const file = await open(temporary, 'wx', 0o600);
  try {
    try {
      await file.writeFile(text);
      await file.sync();
    } finally {
      await file.close();
    }
    await rename(temporary, path);
  } catch (error) {
    // Never left behind: whatever stood in the way, it is tried again later.
    await unlink(temporary).catch(() => {});
    throw error;
  }
}
