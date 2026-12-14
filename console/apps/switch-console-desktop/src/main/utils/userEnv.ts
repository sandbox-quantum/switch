import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { windowsRegistryPath, withWindowsPathEntries } from '@switch-console/agent-providers';
import { getWindowsEnvValue } from '@switch-console/core/exec';
import {
  withWindowsAgyBinDir,
  withWindowsCodexBinDir,
  withWindowsGitBashDir,
  withWindowsInstallerBinDirs,
} from '@switch-console/plugins/agents';
import { grokBuildEnabled } from '@switch-console/shared';
import { log } from '@main/lib/logger';
import { buildExternalToolEnv } from './childProcessEnv';
import { getWindowsPathEnvKey, prependWindowsPathEntry } from './windows-env';

/**
 * Keys that must never be overwritten from the shell env capture.
 *
 * - AppImage runtime vars would corrupt child-process environments when
 *   running from a Linux AppImage bundle.
 * - Electron-specific vars must retain the values Electron set at boot.
 * - NODE_ENV is set by the build toolchain and must not be overridden.
 */
const PRESERVE_KEYS = new Set([
  // AppImage
  'APPDIR',
  'APPIMAGE',
  'ARGV0',
  'CHROME_DESKTOP',
  'GSETTINGS_SCHEMA_DIR',
  'OWD',
  // Electron
  'ELECTRON_RUN_AS_NODE',
  'ELECTRON_NO_ATTACH_CONSOLE',
  'ELECTRON_ENABLE_LOGGING',
  'ELECTRON_ENABLE_STACK_DUMPING',
  // Build toolchain
  'NODE_ENV',
]);

export const SHELL_ENV_CAPTURE_GUARD: Record<string, string> = {
  DISABLE_AUTO_UPDATE: 'true',
};

/** The user's own bin folders installers put CLIs in, read when used: one follows a feature flag. */
function userBinDirs(): string[] {
  return [
    path.join(os.homedir(), '.local', 'bin'),
    path.join(os.homedir(), '.opencode', 'bin'),
    // Grok Build's installer (`grok`, and `agent` for Cursor's name), where
    // the `cursor` provider is Grok Build (`grok_build`).
    ...(grokBuildEnabled() ? [path.join(os.homedir(), '.grok', 'bin')] : []),
  ];
}

function pathEntryExists(entry: string): boolean {
  try {
    return fs.statSync(entry).isDirectory();
  } catch {
    return false;
  }
}

function parseEnvOutput(raw: string): Record<string, string> {
  const result: Record<string, string> = {};
  for (const line of raw.split('\n')) {
    const eq = line.indexOf('=');
    if (eq === -1) continue;
    const key = line.slice(0, eq).trim();
    const value = line.slice(eq + 1);
    if (key && /^[A-Za-z_]\w*$/.test(key)) {
      result[key] = value;
    }
  }
  return result;
}

function mergePath(shellPath: string, currentPath: string): string {
  const sep = process.platform === 'win32' ? ';' : ':';
  const shellEntries = shellPath.split(sep).filter(Boolean);
  const currentEntries = currentPath.split(sep).filter(Boolean);

  // Shell entries first (user's full PATH), then any Electron-only entries not in shell PATH
  const seen = new Set(shellEntries);
  const extra = currentEntries.filter((p) => !seen.has(p));
  return [...shellEntries, ...extra].join(sep);
}

export function ensureUserBinDirsInPath(candidates: string[] = userBinDirs()): string[] {
  const currentPath = process.env.PATH ?? '';
  const entries = currentPath.split(path.delimiter).filter(Boolean);
  const existing = new Set(entries);
  const additions = candidates.filter(
    (candidate) => pathEntryExists(candidate) && !existing.has(candidate)
  );

  if (additions.length === 0) {
    return [];
  }

  process.env.PATH = [...additions, ...entries].join(path.delimiter);
  return additions;
}

export function ensureWindowsNpmGlobalBinInPath(
  env: NodeJS.ProcessEnv = process.env
): string | null {
  const appData = getWindowsEnvValue(env, 'APPDATA');
  if (!appData) return null;

  const npmPath = path.win32.join(appData, 'npm');
  return prependWindowsPathEntry(env, npmPath) ? npmPath : null;
}

/**
 * Adds the folders Windows provider installers write CLIs to without telling
 * a running app: Google's Antigravity installer puts `agy.exe` in
 * `%LOCALAPPDATA%\agy\bin`, and OpenAI's official Codex installer puts
 * `codex.exe` in `%LOCALAPPDATA%\Programs\OpenAI\Codex\bin`, and Cursor's
 * and Kiro's go to `withWindowsInstallerBinDirs`'s. Each adds its folder to the
 * user's PATH, which an app started before the install does not see. Added
 * last, in the same order as the agent controller adds them
 * (`withWindowsAgyBinDir`, `withWindowsCodexBinDir`, then
 * `withWindowsInstallerBinDirs`). Returns the folders added.
 */
export function ensureWindowsUserBinDirsInPath(env: NodeJS.ProcessEnv = process.env): string[] {
  const pathKey = getWindowsPathEnvKey(env);
  const before = env[pathKey] ?? '';
  const localAppData = getWindowsEnvValue(env, 'LOCALAPPDATA');
  const after = withWindowsInstallerBinDirs(
    withWindowsCodexBinDir(withWindowsAgyBinDir(before, localAppData), localAppData),
    localAppData
  );
  if (after === before) return [];
  env[pathKey] = after;
  const had = new Set(before.split(path.win32.delimiter));
  return after.split(path.win32.delimiter).filter((entry) => entry && !had.has(entry));
}

/**
 * Puts Git Bash on PATH for the provider CLIs that run shell commands through
 * it (`withWindowsGitBashDir`), as the agent controller does. Returns the
 * folder added, or null.
 */
export function ensureWindowsGitBashInPath(
  env: NodeJS.ProcessEnv,
  fileExists: (file: string) => boolean
): string | null {
  const pathKey = getWindowsPathEnvKey(env);
  const before = env[pathKey] ?? '';
  const after = withWindowsGitBashDir(
    before,
    {
      localAppData: getWindowsEnvValue(env, 'LOCALAPPDATA'),
      programFiles: getWindowsEnvValue(env, 'ProgramFiles'),
      programFilesX86: getWindowsEnvValue(env, 'ProgramFiles(x86)'),
    },
    fileExists
  );
  if (after === before) return null;
  env[pathKey] = after;
  return after.split(path.win32.delimiter).at(-1)!;
}

/**
 * Brings this process's PATH up to date with what was installed since it
 * started: the PATH the registry now gives a new process (the machine's, then
 * the user's), the user's `.local\\bin` and `.opencode\\bin` (and with `grok_build` on `.grok\\bin`), and the provider folders above. An
 * installer adds its folder to the registry and to nothing already running, so
 * without this a CLI installed from Console reads as not installed until
 * Console restarts. Keeps the current PATH when the registry cannot be read,
 * and says so.
 */
export async function refreshWindowsPath(env: NodeJS.ProcessEnv = process.env): Promise<void> {
  const pathKey = getWindowsPathEnvKey(env);
  const registry = await windowsRegistryPath(env);
  if (registry === null) {
    log.warn(
      'Could not read the PATH from the registry; a CLI installed since Switch Console started may not be found until it restarts'
    );
  } else {
    env[pathKey] = withWindowsPathEntries(env[pathKey] ?? '', registry);
  }
  const userProfile = getWindowsEnvValue(env, 'USERPROFILE');
  if (userProfile) {
    for (const relative of [
      path.win32.join('.local', 'bin'),
      path.win32.join('.opencode', 'bin'),
      ...(grokBuildEnabled() ? [path.win32.join('.grok', 'bin')] : []),
    ]) {
      const folder = path.win32.join(userProfile, relative);
      if (pathEntryExists(folder))
        env[pathKey] = withWindowsPathEntries(env[pathKey] ?? '', folder);
    }
  }
  ensureWindowsNpmGlobalBinInPath(env);
  ensureWindowsUserBinDirsInPath(env);
  ensureWindowsGitBashInPath(env, fs.existsSync);
}

let windowsPathRefresh: Promise<void> | null = null;

/**
 * Refreshes PATH for a CLI that may have been installed since start: the
 * registry's on Windows, the user's own bin folders elsewhere.
 */
export function refreshInstalledCliPath(): Promise<void> {
  if (process.platform !== 'win32') {
    ensureUserBinDirsInPath();
    return Promise.resolve();
  }
  // Readiness checks run side by side; they share one registry read rather
  // than each starting reg.exe and rewriting Path at the same time.
  windowsPathRefresh ??= refreshWindowsPath().finally(() => {
    windowsPathRefresh = null;
  });
  return windowsPathRefresh;
}

/**
 * Spawns `$SHELL -ilc 'env'` with a 5 s timeout. On any error (timeout,
 * missing shell, restricted environment) the function logs a warning and
 * returns — the app continues with whatever `process.env` already contains.
 *
 * After this call returns, all subsequent consumers that inherit `process.env`
 * (execFile, SDK host environment, dependency prober, etc.) automatically see the
 * full PATH, SSH_AUTH_SOCK, and other variables the user's shell init sets.
 */
export async function resolveUserEnv(): Promise<void> {
  if (process.platform === 'win32') {
    // The process inherits its parent's PATH, which stays stale after an
    // installer updates the registry. Read the registry, then add the
    // installer folders that parent never had.
    await refreshInstalledCliPath();
    return;
  }

  const shell = process.env.SHELL ?? (process.platform === 'darwin' ? '/bin/zsh' : '/bin/bash');
  const baseEnv = buildExternalToolEnv();

  try {
    // Route through buildExternalToolEnv so AppImage runtime vars (APPIMAGE,
    // APPDIR, ARGV0, ...) and `/tmp/.mount_*` PATH entries don't leak into
    // the probe shell. Otherwise login-shell hooks that resolve a binary by
    // name through PATH (mise/starship/oh-my-zsh) can re-enter the AppImage
    // and fork-bomb the app on Linux. See #1679.
    const shellEnvProbeOptions = {
      encoding: 'utf8' as const,
      timeout: 5_000,
      maxBuffer: 1024 * 1024,
      env: {
        ...baseEnv,
        ...SHELL_ENV_CAPTURE_GUARD,
      },
      detached: true,
      stdio: ['ignore', 'pipe', 'pipe'] as ['ignore', 'pipe', 'pipe'],
    };
    const result = spawnSync(shell, ['-ilc', 'env'], shellEnvProbeOptions);
    if (result.error) {
      throw result.error;
    }
    const raw = result.stdout;
    const shellEnv = parseEnvOutput(raw);

    for (const [key, value] of Object.entries(shellEnv)) {
      if (PRESERVE_KEYS.has(key)) continue;

      if (key === 'PATH') {
        const current = baseEnv.PATH ?? '';
        process.env.PATH = mergePath(value, current);
      } else {
        process.env[key] = value;
      }
    }

    log.info('[userEnv] Resolved login-shell env', {
      shell,
      pathEntries: process.env.PATH?.split(':').length ?? 0,
    });
  } catch (err: unknown) {
    const message = err instanceof Error ? err.message : String(err);
    log.warn('[userEnv] Failed to resolve login-shell env, falling back to process.env', {
      shell,
      error: message,
    });
  }
}

/**
 * Parses a remote `env` command output into a key→value map.
 * Exported for use by the SSH connection manager.
 */
export function parseRemoteEnvOutput(raw: string): Record<string, string> {
  return parseEnvOutput(raw);
}
