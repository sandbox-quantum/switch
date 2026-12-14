import { readFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { parse, type ParseError } from 'jsonc-parser/lib/esm/main.js';
import { QWEN_SESSION_DIR, realDirectoryUnder } from '../host/managed-skills';
import { writeFileReplacing } from '../host/replace-file';

/**
 * The machine's system-defaults settings file, as Qwen Code 0.29 finds it
 * (`getSystemDefaultsPath` in its `storage-paths-lite.ts`): the file
 * QWEN_CODE_SYSTEM_DEFAULTS_PATH names, else `system-defaults.json` beside the
 * system settings file (`getSystemSettingsPath`, which
 * QWEN_CODE_SYSTEM_SETTINGS_PATH names, else the platform's own).
 */
function systemDefaultsPath(env: Readonly<Record<string, string>>): string {
  if (env.QWEN_CODE_SYSTEM_DEFAULTS_PATH) return env.QWEN_CODE_SYSTEM_DEFAULTS_PATH;
  const settings =
    env.QWEN_CODE_SYSTEM_SETTINGS_PATH ||
    (process.platform === 'darwin'
      ? '/Library/Application Support/QwenCode/settings.json'
      : process.platform === 'win32'
        ? 'C:\\ProgramData\\qwen-code\\settings.json'
        : '/etc/qwen-code/settings.json');
  return join(dirname(settings), 'system-defaults.json');
}

/**
 * The machine's system defaults: `{}` when it has none, or why they could not
 * be read. A copy that left out defaults Switch could not read would drop the
 * machine's policy, so then the session gets no native skills.
 */
async function machineDefaults(
  env: Readonly<Record<string, string>>
): Promise<{ defaults: Record<string, unknown> } | { problem: string }> {
  const path = systemDefaultsPath(env);
  let text: string;
  try {
    text = await readFile(path, 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return { defaults: {} };
    return { problem: `${path} could not be read (${(error as Error).message})` };
  }
  const errors: ParseError[] = [];
  const value: unknown = parse(text, errors, { allowTrailingComma: true });
  if (errors.length || !value || typeof value !== 'object' || Array.isArray(value))
    return { problem: `${path} is not a settings object Switch can read` };
  return { defaults: value as Record<string, unknown> };
}

/**
 * Whether Qwen can be given the session's skills natively: only when the
 * machine's system defaults are missing or readable. Otherwise it is said why,
 * and the session lists its skills in the context instead.
 */
export async function qwenSkillsUsable(env: Record<string, string>): Promise<boolean> {
  const machine = await machineDefaults(env);
  if ('defaults' in machine) return true;
  console.warn(
    `Qwen Code's system defaults ${machine.problem}, so this session lists its Switch skills in the context rather than loading them as Qwen skills.`
  );
  return false;
}

/**
 * Qwen Code adds the folders in its `skills.directories` setting to the ones
 * it scans for skills (Agent Skills, one level deep), merging the lists of
 * every settings scope. Its lowest scope is the system-defaults file, which
 * QWEN_CODE_SYSTEM_DEFAULTS_PATH can name: this writes a copy of the
 * machine's own (if it has one) with `skillsDir` added, in the session's own
 * `provider-home/qwen`, and returns the variable to set. Null when the
 * machine's defaults cannot be read (`qwenSkillsUsable`).
 */
export async function qwenSkillsDefaults(
  env: Readonly<Record<string, string>>,
  skillsDir: string
): Promise<Record<string, string> | null> {
  const machine = await machineDefaults(env);
  if (!('defaults' in machine)) return null;
  const { defaults } = machine;
  const skills =
    defaults.skills && typeof defaults.skills === 'object' && !Array.isArray(defaults.skills)
      ? (defaults.skills as Record<string, unknown>)
      : {};
  const directories = Array.isArray(skills.directories) ? skills.directories : [];
  // Outside the skills folder, which the agent may read without asking: the
  // copy holds every setting of the machine's. `provider-home/qwen`, which
  // session cleanup removes (`removeSessionSkillsDir`).
  const path = join(
    await realDirectoryUnder(dirname(skillsDir), [QWEN_SESSION_DIR]),
    'system-defaults.json'
  );
  await writeFileReplacing(
    path,
    JSON.stringify({
      ...defaults,
      skills: { ...skills, directories: [...directories, skillsDir] },
    })
  );
  return { QWEN_CODE_SYSTEM_DEFAULTS_PATH: path };
}
