import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { parse, type ParseError } from 'jsonc-parser/lib/esm/main.js';

/**
 * The machine's system-defaults settings file, as Qwen Code finds it
 * (`getSystemDefaultsPath` in its `storage-paths-lite.ts`): the file
 * QWEN_CODE_SYSTEM_DEFAULTS_PATH names, else `system-defaults.json` beside the
 * system settings file.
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
 * Qwen Code adds the folders in its `skills.directories` setting to the ones
 * it scans for skills (Agent Skills, one level deep), merging the lists of
 * every settings scope. Its lowest scope is the system-defaults file, which
 * QWEN_CODE_SYSTEM_DEFAULTS_PATH can name: this writes a copy of the
 * machine's own (if it has one) with `skillsDir` added, in a temporary folder
 * outside the working directory and the person's home, and returns the
 * variable to set and how to remove the copy.
 */
export async function qwenSkillsDefaults(
  env: Readonly<Record<string, string>>,
  skillsDir: string
): Promise<{ env: Record<string, string>; cleanup: () => Promise<void> }> {
  let defaults: Record<string, unknown> = {};
  const text = await readFile(systemDefaultsPath(env), 'utf8').catch(() => null);
  if (text !== null) {
    const errors: ParseError[] = [];
    const value: unknown = parse(text, errors, { allowTrailingComma: true });
    if (!errors.length && value && typeof value === 'object' && !Array.isArray(value))
      defaults = value as Record<string, unknown>;
  }
  const skills =
    defaults.skills && typeof defaults.skills === 'object' && !Array.isArray(defaults.skills)
      ? (defaults.skills as Record<string, unknown>)
      : {};
  const directories = Array.isArray(skills.directories) ? skills.directories : [];
  const dir = await mkdtemp(join(tmpdir(), 'switch-qwen-'));
  const path = join(dir, 'system-defaults.json');
  await writeFile(
    path,
    JSON.stringify({
      ...defaults,
      skills: { ...skills, directories: [...directories, skillsDir] },
    }),
    { mode: 0o600 }
  );
  return {
    env: { QWEN_CODE_SYSTEM_DEFAULTS_PATH: path },
    cleanup: () => rm(dir, { recursive: true, force: true }),
  };
}
