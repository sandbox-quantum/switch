import { readFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { log } from '@main/lib/logger';

const VERTEX_VARIABLE = 'CLAUDE_CODE_USE_VERTEX';

/** The values Claude Code takes a yes/no variable to mean yes by, as it reads them. */
const TRUTHY = new Set(['1', 'true', 'yes', 'on']);

/** Claude Code's own user settings, where its `env` block lives: under `CLAUDE_CONFIG_DIR` when set. */
export function localClaudeSettingsPath(env: NodeJS.ProcessEnv): string {
  return join(env.CLAUDE_CONFIG_DIR || join(homedir(), '.claude'), 'settings.json');
}

/**
 * Whether Claude Code on this computer runs on Google Vertex AI, from what
 * it reads itself: `CLAUDE_CODE_USE_VERTEX` in the `env` block of its user
 * settings, which Claude Code applies over the environment it starts in, else
 * in `env` (the login-shell environment Console resolved at start). A
 * settings file that cannot be read as JSON is left out, with a warning: this
 * only decides which login is offered first.
 */
export async function localClaudeUsesVertex(
  env: NodeJS.ProcessEnv,
  settingsPath: string
): Promise<boolean> {
  const fromSettings = await settingsValue(settingsPath);
  const value = fromSettings ?? env[VERTEX_VARIABLE];
  return value !== undefined && TRUTHY.has(value.trim().toLowerCase());
}

/** `CLAUDE_CODE_USE_VERTEX` as the settings file's `env` block sets it; undefined where it does not. */
async function settingsValue(path: string): Promise<string | undefined> {
  let raw: string;
  try {
    raw = await readFile(path, 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT')
      log.warn('Could not read Claude Code settings to see whether it uses Vertex AI', {
        path,
        error: error instanceof Error ? error.message : String(error),
      });
    return undefined;
  }
  let settings: unknown;
  try {
    settings = JSON.parse(raw);
  } catch {
    log.warn('Claude Code settings are not JSON; not reading whether it uses Vertex AI there', {
      path,
    });
    return undefined;
  }
  const block =
    settings && typeof settings === 'object' ? (settings as { env?: unknown }).env : undefined;
  if (!block || typeof block !== 'object') return undefined;
  const value = (block as Record<string, unknown>)[VERTEX_VARIABLE];
  return typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'
    ? String(value)
    : undefined;
}
