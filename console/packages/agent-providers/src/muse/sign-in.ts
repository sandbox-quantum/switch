import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { readiness, signInWith, type ProviderReadiness, type SignInCheckInput } from '../readiness';

export const MUSE_LOGIN = 'muse login';
export const MUSE_INHERIT_ENV = ['META_API_KEY'] as const;

/**
 * Where Switch keeps a Muse Code sign-in given to the machine
 * (`<folder>/muse/auth.json`). Switch's own variable, not XDG_CONFIG_HOME:
 * Muse 1.4.28 reads its sign-in only from its config folder, which moves only
 * with XDG_CONFIG_HOME (or HOME), and setting that for the agent would move
 * git's, gh's and every other tool's config folder with it. Muse's adapter
 * makes this folder an overlay of the person's own config folder
 * (`museConfigOverlay`) and runs `muse serve` on it.
 */
export const MUSE_CONFIG_HOME_ENV = 'SWITCH_MUSE_CONFIG_HOME';

/**
 * The configuration directory Muse Code reads `auth.json` and `settings.json`
 * from under `env`: `$XDG_CONFIG_HOME/muse` when set, else `%APPDATA%\muse`
 * on Windows or `~/.config/muse` on macOS and Linux.
 */
export function museConfigDir(env: Record<string, string | undefined>): string {
  const xdg = env.XDG_CONFIG_HOME?.trim();
  if (xdg) return join(xdg, 'muse');
  if (process.platform === 'win32') {
    const appData = env.APPDATA?.trim();
    if (appData) return join(appData, 'muse');
  }
  const home = env.HOME?.trim() || env.USERPROFILE?.trim() || homedir();
  return join(home, '.config', 'muse');
}

/**
 * Every `auth.json` location the Muse CLI may have written under `env`, in
 * the order they are checked. A given sign-in (`SWITCH_MUSE_CONFIG_HOME`) wins
 * over everything else. With `XDG_CONFIG_HOME` set the CLI uses only
 * `$XDG_CONFIG_HOME/muse`; without it, recent CLI builds write
 * `~/.config/muse` on every platform, Windows included, while older ones
 * used `%APPDATA%\muse` there — so Windows checks both.
 */
export function museAuthFilePaths(env: Record<string, string | undefined>): string[] {
  const given = env[MUSE_CONFIG_HOME_ENV]?.trim();
  if (given) {
    return [join(given, 'muse', 'auth.json')];
  }
  if (env.XDG_CONFIG_HOME?.trim()) {
    return [join(env.XDG_CONFIG_HOME.trim(), 'muse', 'auth.json')];
  }
  const paths: string[] = [];
  if (process.platform === 'win32') {
    const appData = env.APPDATA?.trim();
    if (appData) paths.push(join(appData, 'muse', 'auth.json'));
  }
  const home = env.HOME?.trim() || env.USERPROFILE?.trim() || homedir();
  paths.push(join(home, '.config', 'muse', 'auth.json'));
  return paths;
}

/** The `auth.json` a Muse session under `env` signs in with: a given sign-in's, else the person's own. */
export function museAuthFilePath(env: Record<string, string | undefined>): string {
  const paths = museAuthFilePaths(env);
  return paths.find((path) => existsSync(path)) ?? paths[0]!;
}

export function hasMuseCredentials(parsed: unknown): boolean {
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return false;
  const record = parsed as Record<string, unknown>;
  if ('providers' in record) {
    const providers = record.providers;
    return Boolean(
      providers &&
      typeof providers === 'object' &&
      !Array.isArray(providers) &&
      Object.keys(providers).length > 0
    );
  }
  return Object.keys(record).some((key) => key !== 'schema_version');
}

export async function hasMuseAuthFile(env: Record<string, string | undefined>): Promise<boolean> {
  for (const path of museAuthFilePaths(env)) {
    let raw: string;
    try {
      raw = await readFile(path, 'utf8');
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') continue;
      throw error;
    }
    if (hasMuseCredentials(JSON.parse(raw))) return true;
  }
  return false;
}

/**
 * Checks whether Muse Code is signed in without running `muse login` or
 * opening a browser: `META_API_KEY` in the environment takes precedence,
 * followed by a credentialed `auth.json` at any location in
 * {@link museAuthFilePaths}.
 */
export async function checkMuseSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  if (input.env.META_API_KEY?.trim()) {
    return readiness('authenticated', 'Signed in with META_API_KEY.');
  }
  try {
    if (await hasMuseAuthFile(input.env)) {
      return readiness('authenticated', 'Signed in.');
    }
  } catch (error) {
    return readiness(
      'unknown',
      `Could not read Muse Code's auth.json: ${(error as Error).message}`
    );
  }
  return readiness('unauthenticated', signInWith(MUSE_LOGIN));
}
